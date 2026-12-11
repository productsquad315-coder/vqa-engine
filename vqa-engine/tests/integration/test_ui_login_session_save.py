"""`ui.login`'s session must never corrupt silently.

If saving the session after a successful login fails (disk full, permissions,
whatever), every subsequent test for the rest of the run must be Blocked with
that specific error -- not silently proceed with no session and no
explanation, which is what happened before this was fixed: the failure
escaped the login flow's own try/except uncaught, leaving
`_login_attempted=True` but `_login_error=None`, so every later `new_page()`
call read that as "no login configured" and created unauthenticated pages
with zero indication anything had gone wrong.
"""

from __future__ import annotations

import pytest
from fake_chat_app.server import LiveChatServer
from playwright.sync_api import BrowserContext, sync_playwright

from vqa.config import UIConfig
from vqa.execution.ui import UIBlocked, UIRuntime


@pytest.fixture(scope="module")
def chat_server():
    server = LiveChatServer()
    server.start()
    yield server
    server.stop()


class _FakeTransport:
    def __init__(self, playwright):
        self.playwright = playwright


def _login_steps():
    return [
        {"goto": "/login"},
        {"fill": {"selector": "#username", "value": "demo"}},
        {"fill": {"selector": "#password", "value": "demo123"}},
        {"click": "#login-submit"},
        {"expect_url": {"contains": "/dashboard"}},
    ]


def test_a_failed_session_save_blocks_every_later_page_consistently(monkeypatch, chat_server):
    def _boom(self, *, path=None):
        raise OSError("simulated disk full")

    monkeypatch.setattr(BrowserContext, "storage_state", _boom)

    with sync_playwright() as p:
        transport = _FakeTransport(p)
        config = UIConfig(**{"login": {"steps": _login_steps()}})
        runtime = UIRuntime(transport, chat_server.base_url, config)
        try:
            with pytest.raises(UIBlocked) as first:
                runtime.new_page()
            with pytest.raises(UIBlocked) as second:
                runtime.new_page()
        finally:
            runtime.close()

    for exc_info in (first, second):
        message = str(exc_info.value)
        assert "could not save the login session" in message
        assert "simulated disk full" in message
