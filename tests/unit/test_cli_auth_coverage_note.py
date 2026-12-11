"""`qa lint` names which operations have no declared security scheme in the
spec, so G13 (auth enforcement -- rules/auth_enforcement.py) generating zero
tests for them is visible, not silent. Found during an adversarial pass: the
Coverage Gate is satisfied by G1's happy-path test alone, so a project could
previously have zero auth-enforcement coverage on every operation and never
be told. Informational only (never a failure) -- a genuinely fully-public
API (no operation anywhere declares security) is a normal, intentional
shape, not a gap, so the note only fires when SOME but not all operations
declare one."""

import json

import pytest
import yaml

from vqa.cli import main

_MIXED_SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "Mixed Auth API", "version": "1.0"},
    "components": {
        "securitySchemes": {"apiKey": {"type": "apiKey", "in": "header", "name": "X-Api-Key"}}
    },
    "paths": {
        "/public": {
            "get": {"operationId": "getPublic", "responses": {"200": {"description": "ok"}}}
        },
        "/private": {
            "get": {
                "operationId": "getPrivate",
                "security": [{"apiKey": []}],
                "responses": {"200": {"description": "ok"}},
            }
        },
    },
}

_FULLY_PUBLIC_SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "Fully Public API", "version": "1.0"},
    "paths": {
        "/a": {"get": {"operationId": "getA", "responses": {"200": {"description": "ok"}}}},
        "/b": {"get": {"operationId": "getB", "responses": {"200": {"description": "ok"}}}},
    },
}


def _project(tmp_path, spec):
    (tmp_path / "openapi.json").write_text(json.dumps(spec), encoding="utf-8")
    (tmp_path / "qa.yaml").write_text(
        yaml.safe_dump(
            {
                "spec": "openapi.json",
                "environments": {"local": {"url": "http://127.0.0.1:8000"}},
                "validation_error_status": 422,
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def test_lint_names_operations_with_no_declared_security_scheme(tmp_path, capsys):
    exit_code = main(["lint", str(_project(tmp_path, _MIXED_SPEC))])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "getPublic" in captured.out
    assert "getPrivate" not in captured.out
    assert "1/2 operation(s) have no declared security requirement" in captured.out


def test_lint_stays_silent_when_every_operation_is_equally_unauthenticated(tmp_path, capsys):
    exit_code = main(["lint", str(_project(tmp_path, _FULLY_PUBLIC_SPEC))])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "declared security" not in captured.out


def test_lint_stays_silent_when_every_operation_declares_security(tmp_path, capsys):
    spec = json.loads(json.dumps(_MIXED_SPEC))
    spec["paths"]["/public"]["get"]["security"] = [{"apiKey": []}]
    exit_code = main(["lint", str(_project(tmp_path, spec))])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "declared security" not in captured.out
