"""A minimal FastAPI app implementing just enough of the sample Widget API
(tests/fixtures/sample_api/openapi.json) to exercise the execution layer
end-to-end: in-memory storage, create/get/patch/delete + an audit trail,
plus simplistic API-key enforcement.

Field names and error codes mirror the spec fixture exactly so this app's
own behavior is schema-compatible with it (used again in M5's contract
checks). This stands in for the real ScendQR pilot's fake server described
in the build document, adapted to the generic sample spec since the real
ScendQR spec has not been supplied yet.
"""

from __future__ import annotations

import itertools
from typing import Literal, Optional

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

app = FastAPI(title="Fake Widget API")

_widgets: dict[str, dict] = {}
_events: dict[str, list[dict]] = {}
_id_counter = itertools.count(1)


class ErrorEnvelope(BaseModel):
    error_code: str
    message: str


def _error(status_code: int, error_code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=ErrorEnvelope(error_code=error_code, message=message).model_dump(),
    )


@app.exception_handler(RequestValidationError)
async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's own default 422 body ({"detail": [...]}) does NOT match this
    # spec's declared ErrorEnvelope schema for 422 responses. A real API
    # would need to do the same reshaping to keep its error responses
    # spec-compliant -- this is exactly the kind of mismatch G4's contract
    # check is built to catch, so the fake server has to get it right too.
    first = exc.errors()[0] if exc.errors() else {}
    field = ".".join(str(p) for p in first.get("loc", [])[1:])  # drop "body"/"query" prefix
    message = f"{field}: {first.get('msg', 'invalid request')}" if field else "invalid request"
    return _error(422, "VALIDATION_ERROR", message)


# -- auth (mirrors the ScendQR pilot's inferred-but-unconfirmed behavior --
# see fixtures/sample_project/cases/auth.yaml): every route but /health
# requires a non-empty, recognized X-Widget-API-Key header. Two keys are
# recognized, each its own tenant -- used by the G7 cross-tenant isolation
# integration test (test_m9_cross_tenant.py). ------------------------------

_VALID_KEYS = {"test-secret-value": "tenant_a", "test-secret-value-2": "tenant_b"}

# Test-only toggle: when False, `get_widget` stops checking tenant ownership
# -- simulates a real app with a genuine cross-tenant data leak, so the G7
# integration test can prove the isolation CHECK actually catches one, not
# just that it passes when nothing is wrong. Always True outside tests.
_TENANT_ISOLATION_ENABLED = True


class _AuthError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str):
        self.status_code = status_code
        self.error_code = error_code
        self.message = message


@app.exception_handler(_AuthError)
async def _handle_auth_error(request: Request, exc: _AuthError) -> JSONResponse:
    return _error(exc.status_code, exc.error_code, exc.message)


def require_api_key(x_widget_api_key: Optional[str] = Header(default=None)) -> str:
    if not x_widget_api_key:
        raise _AuthError(401, "AUTH_MISSING_API_KEY", "X-Widget-API-Key header is required")
    tenant = _VALID_KEYS.get(x_widget_api_key)
    if tenant is None:
        raise _AuthError(401, "AUTH_INVALID_API_KEY", "X-Widget-API-Key is not valid")
    return tenant


# -- models -------------------------------------------------------------


class WidgetMetadata(BaseModel):
    note: str


class WidgetCreate(BaseModel):
    app_id: str
    label: str = Field(min_length=3, max_length=20)
    quantity: int = Field(ge=1, le=100)
    asset_type: Literal["sticker", "badge", "coin"]
    tags: list[str] = Field(default_factory=list, min_length=0, max_length=5)
    metadata: WidgetMetadata


class WidgetPatch(BaseModel):
    action: Literal["activate", "deactivate"]


class Widget(BaseModel):
    widget_id: str
    app_id: str
    status: str


class AuditEvent(BaseModel):
    event_id: str
    previous_event_id: Optional[str] = None


class AuditLog(BaseModel):
    events: list[AuditEvent]


class Health(BaseModel):
    status: str


# -- routes ---------------------------------------------------------------


@app.get("/health", response_model=Health)
def health_check():
    return Health(status="ok")


@app.post("/widgets", response_model=Widget, status_code=201)
def create_widget(payload: WidgetCreate, tenant: str = Depends(require_api_key)):
    widget_id = f"w_{next(_id_counter)}"
    widget = {"widget_id": widget_id, "app_id": payload.app_id, "status": "draft", "tenant": tenant}
    _widgets[widget_id] = widget
    _events[widget_id] = []
    _record_event(widget_id, "created")
    return Widget(widget_id=widget_id, app_id=payload.app_id, status="draft")


@app.get("/widgets/{widget_id}")
def get_widget(widget_id: str, tenant: str = Depends(require_api_key)):
    widget = _widgets.get(widget_id)
    if widget is None or (_TENANT_ISOLATION_ENABLED and widget["tenant"] != tenant):
        return _error(404, "NOT_FOUND_WIDGET", f"no widget with id {widget_id!r}")
    return Widget(widget_id=widget["widget_id"], app_id=widget["app_id"], status=widget["status"])


_TRANSITIONS = {
    "activate": {"from": {"draft", "deactivated"}, "to": "active", "conflict": "CONFLICT_WIDGET_ALREADY_ACTIVE"},
    "deactivate": {"from": {"active"}, "to": "deactivated", "conflict": "CONFLICT_WIDGET_NOT_ACTIVE"},
}


@app.patch("/widgets/{widget_id}", dependencies=[Depends(require_api_key)])
def patch_widget(widget_id: str, payload: WidgetPatch):
    widget = _widgets.get(widget_id)
    if widget is None:
        return _error(404, "NOT_FOUND_WIDGET", f"no widget with id {widget_id!r}")
    if widget["status"] == "deleted":
        return _error(409, "CONFLICT_WIDGET_DELETED", "widget has been deleted")

    rule = _TRANSITIONS[payload.action]
    if widget["status"] not in rule["from"]:
        return _error(409, rule["conflict"], f"cannot {payload.action} a widget in status {widget['status']!r}")

    widget["status"] = rule["to"]
    _record_event(widget_id, payload.action)
    return Widget(widget_id=widget["widget_id"], app_id=widget["app_id"], status=widget["status"])


@app.delete("/widgets/{widget_id}", status_code=204, dependencies=[Depends(require_api_key)])
def delete_widget(widget_id: str):
    widget = _widgets.get(widget_id)
    if widget is None:
        return _error(404, "NOT_FOUND_WIDGET", f"no widget with id {widget_id!r}")
    if widget["status"] == "deleted":
        # Deliberately NOT idempotent -- mirrors real APIs (e.g. ScendQR's
        # revokeCode) that reject re-deleting/re-revoking an already-deleted
        # resource with a conflict, rather than silently no-op'ing.
        return _error(409, "CONFLICT_WIDGET_DELETED", "widget already deleted")
    widget["status"] = "deleted"  # soft delete
    _record_event(widget_id, "deleted")
    return Response(status_code=204)


@app.get("/widgets/{widget_id}/events", response_model=AuditLog, dependencies=[Depends(require_api_key)])
def get_widget_audit(widget_id: str):
    events = _events.get(widget_id, [])
    return AuditLog(events=[AuditEvent(**e) for e in events])


def _record_event(widget_id: str, kind: str) -> None:
    history = _events.setdefault(widget_id, [])
    previous = history[-1]["event_id"] if history else None
    event_id = f"evt_{widget_id}_{len(history) + 1}"
    history.append({"event_id": event_id, "previous_event_id": previous})


def reset_state() -> None:
    """Test-only: wipe in-memory storage between test runs."""
    _widgets.clear()
    _events.clear()
    set_tenant_isolation_enabled(True)


def set_tenant_isolation_enabled(enabled: bool) -> None:
    """Test-only: toggle off to simulate a real app with a genuine
    cross-tenant data leak in `get_widget` -- see _TENANT_ISOLATION_ENABLED."""
    global _TENANT_ISOLATION_ENABLED
    _TENANT_ISOLATION_ENABLED = enabled
