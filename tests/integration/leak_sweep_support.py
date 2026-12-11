"""Helpers for test_secret_leak_sweep.py: a canary-aware fake API, a project
builder that feeds canary secrets through every config door, and a scanner
that looks for every encoding of every canary in everything a run produced."""

from __future__ import annotations

import base64
import http.server
import io
import json
import re
import threading
import zipfile
from pathlib import Path
from urllib.parse import quote, quote_plus

import yaml

# Distinct canaries per door. Values are header-safe ASCII; the "quote" one
# carries characters that change under JSON / XML / URL encoding.
CANARIES = {
    "CANARY_KEY": "CANARY-KEY-1f3a9c0de5b7aa01",
    "CANARY_TENANT": "CANARY-TENANT-77d2e1c4b9a3f600",
    "CANARY_ENVTOK": "CANARY-ENVTOK-5c8b21e07fd94a13",
    "CANARY_PATH": "CANARY-PATH-0a1b2c3d4e5f6a7b",
    "CANARY_QUERY": "CANARY-QUERY-9e8d7c6b5a493827",
    "CANARY_QUERY2": "CANARY-QUERY2-13579bdf02468ace",
    "CANARY_HDR": "CANARY-HDR-aa11bb22cc33dd44",
    "CANARY_PW": "CANARY-PW-q&x<1>\"z'-e8f7a6b5c4d3",
    "CANARY_FIXTURE": "CANARY-FIXTURE-c0ffee00deadbeef",
    "CANARY_DATA": "CANARY-DATA-feedface12345678",
    "CANARY_LOCAL": "CANARY-LOCAL-0f1e2d3c4b5a6978",
    "CANARY_ENVBODY": "CANARY-ENVBODY-abcdef0123456789",
}
# Minted by the fake server (response body / response headers / error text).
SERVER_CANARIES = {
    "SRV_TOKEN": "CANARY-SRVTOKEN-6d5c4b3a29181716",
    "SRV_COOKIE": "CANARY-SRVCOOKIE-0102030405060708",
    "SRV_REDIRECT": "CANARY-SRVREDIR-a1a2a3a4a5a6a7a8",
}
ENV_NAMES = {"CANARY_ENVTOK", "CANARY_ENVBODY"}  # supplied via ${env:...}
LOCAL_NAMES = {"CANARY_LOCAL"}  # supplied only via .secrets.yaml


def all_canaries() -> dict[str, str]:
    return {**CANARIES, **SERVER_CANARIES}


def variants(value: str) -> set[str]:
    out = {value, quote(value, safe=""), quote_plus(value), quote(value), json.dumps(value)[1:-1]}
    out.add(value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))
    raw = value.encode()
    for offset in range(3):  # base64 of the value at any alignment inside a longer string
        enc = base64.b64encode(b"x" * offset + raw).decode()
        skip = {0: 0, 1: 2, 2: 3}[offset]  # leading chars influenced by the padding bytes
        core = enc.rstrip("=")[skip: len(enc.rstrip("=")) - 2]
        if len(core) >= 12:
            out.add(core)
        enc_u = base64.urlsafe_b64encode(b"x" * offset + raw).decode().rstrip("=")
        core_u = enc_u[skip: len(enc_u) - 2]
        if len(core_u) >= 12:
            out.add(core_u)
    out.add(raw.hex())
    for i in range(0, max(1, len(value) - 11), 6):  # 12+ char fragments
        out.add(value[i: i + 12])
    out.add(value[-12:])
    return {v for v in out if len(v) >= 12}


class FakeApi:
    def __init__(self):
        self.seen: list[dict] = []
        self.fail_delete = False
        self._ids = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _read(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n).decode() if n else ""

            def _send(self, status, body=None, headers=None, text=None, ctype_override=None):
                payload = b""
                ctype = "application/json"
                if text is not None:
                    payload, ctype = text.encode(), ctype_override or "text/plain"
                elif body is not None:
                    payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)) if status != 204 else "0")
                self.send_header("Set-Cookie", f"sid={SERVER_CANARIES['SRV_COOKIE']}; Path=/; HttpOnly")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if status != 204:
                    self.wfile.write(payload)

            def _handle(self):
                raw = self._read()
                outer.seen.append({
                    "method": self.command, "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()}, "body": raw,
                })
                path = self.path.split("?", 1)[0]
                auth = self.headers.get("Authorization", "")
                key = self.headers.get("X-Api-Key", "")
                echo_case = self.headers.get("X-Case-Key", "")
                if path in ("/login", "/") and self.command == "GET":
                    page = (
                        "<html><head><title>app</title></head><body><h1>app</h1>"
                        "<input id='user'><input id='pw' type='password'><button id='go' "
                        "onclick=\"var v=document.getElementById('pw').value;"
                        "localStorage.setItem('session',v);"
                        "document.getElementById('out').textContent='welcome '+v;"
                        "console.error('login echo '+v)\">go</button><div id='out'></div>"
                        "<a href='/'>home</a><script>var sv=localStorage.getItem('session');"
                        "if(sv){document.getElementById('out').textContent='hi '+sv;"
                        "console.error('stored session '+sv)}</script></body></html>"
                    )
                    return self._send(200, text=page, headers={"X-Html": "1"}, ctype_override="text/html")
                if path == "/hangup":
                    self.close_connection = True
                    self.connection.close()
                    return
                if path == "/redirect":
                    return self._send(302, {"moved": True}, {
                        "Location": f"/me?token={SERVER_CANARIES['SRV_REDIRECT']}"})
                if path == "/boom":
                    return self._send(500, text=f"internal error while handling Authorization={auth} key={key} case={echo_case}")
                if path == "/login" and self.command == "POST":
                    return self._send(200, {"access_token": SERVER_CANARIES["SRV_TOKEN"], "user_id": "u1"})
                if path.startswith("/session/"):
                    return self._send(204)
                if path == "/me":
                    if self.headers.get("X-Session-Id") == SERVER_CANARIES["SRV_TOKEN"] or \
                            auth == f"Bearer {SERVER_CANARIES['SRV_TOKEN']}":
                        return self._send(200, {"user": "u1"})
                    return self._send(401, {"error_code": "AUTH", "message": f"bad credentials auth={auth} key={key}"})
                if path.startswith("/echo/"):
                    return self._send(200, {"echoed": echo_case, "tag": path.split("/", 2)[2], "ok": True})
                if path == "/items" and self.command == "POST":
                    outer._ids += 1
                    return self._send(201, {"item_id": f"i{outer._ids}"})
                if path.startswith("/items/"):
                    if self.command == "DELETE":
                        if outer.fail_delete:
                            return self._send(500, {"error_code": "CLEANUP_BROKEN",
                                                    "message": f"cannot delete using key {key} tenant {self.headers.get('X-Tenant-Secret', '')}"})
                        return self._send(204)
                    return self._send(200, {"item_id": path.rsplit("/", 1)[1], "name": "n"})
                self._send(404, {"error_code": "NOT_FOUND", "message": f"no route {self.path} for key {key}"})

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _obj(props: dict, required=None) -> dict:
    return {"type": "object", "properties": {k: {"type": v} for k, v in props.items()},
            **({"required": required} if required else {})}


def _op(opid, method, resp_status, schema=None, params=None, body=None):
    op = {"operationId": opid, "responses": {str(resp_status): {"description": "ok"}}}
    if schema is not None:
        op["responses"][str(resp_status)]["content"] = {"application/json": {"schema": schema}}
    if params:
        op["parameters"] = params
    if body is not None:
        op["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
    return method, op


def build_spec() -> dict:
    paths: dict = {}

    def add(path, method, op):
        paths.setdefault(path, {})[method] = op

    add("/login", *_op("login", "post", 200, _obj({"access_token": "string", "user_id": "string"}),
                       body=_obj({"username": "string", "password": "string"}, ["username", "password"])))
    add("/me", *_op("me", "get", 200, _obj({"user": "string"})))
    add("/echo/{tag}", *_op("echo", "get", 200, _obj({"echoed": "string", "tag": "string", "ok": "boolean"}),
                            params=[{"name": "tag", "in": "path", "required": True, "schema": {"type": "string"}},
                                    {"name": "q", "in": "query", "schema": {"type": "string"}}]))
    add("/items", *_op("createItem", "post", 201, _obj({"item_id": "string"}),
                       body=_obj({"name": "string", "note": "string"}, ["name", "note"])))
    pid = [{"name": "item_id", "in": "path", "required": True, "schema": {"type": "string"}}]
    add("/items/{item_id}", *_op("getItem", "get", 200, _obj({"item_id": "string", "name": "string"}), params=pid))
    paths["/items/{item_id}"]["delete"] = _op("deleteItem", "delete", 204, params=pid)[1]
    paths["/session/{user_id}"] = {"delete": _op("logout", "delete", 204, params=[
        {"name": "user_id", "in": "path", "required": True, "schema": {"type": "string"}}])[1]}
    add("/boom", *_op("boom", "get", 200, _obj({"ok": "boolean"})))
    add("/hangup", *_op("hangup", "get", 200, _obj({"ok": "boolean"}),
                        params=[{"name": "q", "in": "query", "schema": {"type": "string"}}]))
    add("/redirect", *_op("redirect", "get", 200, _obj({"ok": "boolean"})))
    return {"openapi": "3.0.3", "info": {"title": "sweep", "version": "1"}, "paths": paths}


def build_project(root: Path, base_url: str, monkeypatch, *, cleanup_failure: bool = True) -> Path:
    """Write a project whose every config door carries a canary."""
    root.mkdir(parents=True, exist_ok=True)
    for name, value in CANARIES.items():
        if name in LOCAL_NAMES:
            continue
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("CANARY_LOCAL", raising=False)
    (root / ".secrets.yaml").write_text(yaml.safe_dump({"CANARY_LOCAL": CANARIES["CANARY_LOCAL"]}), encoding="utf-8")
    (root / ".gitignore").write_text(".secrets.yaml\n", encoding="utf-8")
    (root / "openapi.json").write_text(json.dumps(build_spec()), encoding="utf-8")
    qa = {
        "spec": "openapi.json",
        "validation_error_status": 400,
        "environments": {"local": {"url": base_url, "headers": {
            "X-Api-Key": "${secret:CANARY_KEY}",
            "X-Tenant-Secret": "${secret:CANARY_TENANT}",
            "Authorization": "Bearer ${env:CANARY_ENVTOK}",
        }}},
        "coverage_exceptions": [],
    }
    (root / "qa.yaml").write_text(yaml.safe_dump(qa), encoding="utf-8")
    (root / "resources.yaml").write_text(yaml.safe_dump({
        "resources": {"session": {"created_by": ["login"], "id": "$.user_id",
                                  "cleanup": {"operation": "logout", "path": {"user_id": "{id}"}}},
                      "item": {"created_by": ["createItem"], "id": "$.item_id",
                               "cleanup": {"operation": "deleteItem", "path": {"item_id": "{id}"}}}},
        "fixtures": {"item": [{"operation": "createItem",
                               "body": {"name": "fx", "note": "${secret:CANARY_FIXTURE}"}}]},
        "bind": {"path.item_id": "item"},
    }), encoding="utf-8")
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "common.yaml").write_text(yaml.safe_dump({
        "createItem": {"body.name": "data-item", "body.note": "${secret:CANARY_DATA}"},
        "login": {"body.username": "admin", "body.password": "${secret:CANARY_PW}"},
        "echo": {"path.tag": "plain", "query.q": "${env:CANARY_ENVBODY}"},
    }), encoding="utf-8")
    (root / "cases").mkdir(exist_ok=True)
    (root / "cases" / "sweep.yaml").write_text(yaml.safe_dump([
        {"name": "echo passes", "operation": "echo", "path": {"tag": "${secret:CANARY_PATH}"},
         "query": {"q": "${secret:CANARY_QUERY}"}, "headers": {"X-Case-Key": "${secret:CANARY_HDR}"},
         "expect": {"status": 200}, "source": "sweep"},
        {"name": "echo fails", "operation": "echo", "path": {"tag": "${secret:CANARY_PATH}"},
         "query": {"q": "${secret:CANARY_QUERY}"}, "headers": {"X-Case-Key": "${secret:CANARY_HDR}"},
         "expect": {"status": 200, "body": {"echoed": "nope"}}, "source": "sweep"},
        {"name": "login flow passes", "workflow": [
            {"operation": "login", "body": {"username": "admin", "password": "${secret:CANARY_PW}"},
             "save": {"tok": "$.access_token"}},
            {"operation": "me", "headers": {"Authorization": "Bearer ${tok}"}, "expect": {"status": 200}},
        ], "source": "sweep"},
        {"name": "login flow fails", "workflow": [
            {"operation": "login", "body": {"username": "admin", "password": "${secret:CANARY_PW}"},
             "save": {"tok": "$.access_token"}},
            {"operation": "me", "headers": {"X-Session-Id": "${tok}"}, "expect": {"status": 200, "body": {"user": "zzz"}}},
        ], "source": "sweep"},
        {"name": "server error text", "operation": "boom", "headers": {"X-Case-Key": "${secret:CANARY_HDR}"},
         "expect": {"status": 200}, "source": "sweep"},
        {"name": "transport error", "operation": "hangup", "query": {"q": "${secret:CANARY_QUERY2}"},
         "expect": {"status": 200}, "source": "sweep"},
        {"name": "redirect location", "operation": "redirect", "expect": {"status": 200}, "source": "sweep"},
    ]), encoding="utf-8")
    return root


def _scan_bytes(label: str, data: bytes, needles: dict[str, bytes], hits: list[str]) -> None:
    for tag, needle in needles.items():
        if needle in data:
            hits.append(f"{label}: {tag.split(chr(91))[0]}")


def _needles() -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for name, value in all_canaries().items():
        for v in variants(value):
            out[f"{name}[{v}]"] = v.encode()
            out[f"{name}[{v}]/utf16"] = v.encode("utf-16-le")
    return out


def scan_bytes_deep(label: str, data: bytes, needles: dict[str, bytes], hits: list[str], depth: int = 0) -> None:
    _scan_bytes(label, data, needles, hits)
    if depth < 4 and data[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for info in zf.infolist():
                    inner = zf.read(info)
                    scan_bytes_deep(f"{label}!{info.filename}", inner, needles, hits, depth + 1)
                    _scan_bytes(f"{label}!{info.filename}(xml-unescaped)",
                                _xml_unescape(inner), needles, hits)
        except zipfile.BadZipFile:
            pass


def _xml_unescape(data: bytes) -> bytes:
    text = data.decode("utf-8", errors="ignore")
    for a, b in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&amp;", "&")):
        text = text.replace(a, b)
    return text.encode()


def scan_tree(root: Path, hits: list[str], skip_names: tuple[str, ...] = (".secrets.yaml",)) -> int:
    needles = _needles()
    count = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name in skip_names:
            continue
        count += 1
        scan_bytes_deep(str(path.relative_to(root)), path.read_bytes(), needles, hits)
        scan_bytes_deep(str(path.relative_to(root)) + "(name)", str(path.relative_to(root)).encode(), needles, hits)
    return count


def scan_text(label: str, text: str, hits: list[str]) -> None:
    scan_bytes_deep(label, text.encode("utf-8", errors="replace"), _needles(), hits)


# Config files legitimately written by the harness itself (inputs, not outputs).
INPUT_FILES = {"qa.yaml", "resources.yaml", "cases/sweep.yaml", "data/common.yaml", ".secrets.yaml"}
