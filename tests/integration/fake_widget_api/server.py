"""Runs the fake Widget API in a background thread, bound to localhost, with
no manual steps -- started/stopped entirely from a pytest fixture."""

from __future__ import annotations

import socket
import threading
import time

import httpx
import uvicorn

from .app import app, reset_state, set_false_success_update, set_tenant_isolation_enabled


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveServer:
    def __init__(self):
        # The FastAPI app is module-global, so every server instance shares
        # its in-memory fault toggles and records. Start each integration
        # target from a genuinely clean state to prevent order-dependent
        # false successes/failures across the full suite.
        reset_state()
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self, timeout: float = 10.0) -> None:
        self._thread.start()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._server.started:
                break
            time.sleep(0.02)
        else:
            raise RuntimeError("fake widget API server did not start in time")
        # Extra readiness check against the actual socket.
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                httpx.get(f"{self.base_url}/health", timeout=0.5)
                return
            except httpx.HTTPError:
                time.sleep(0.02)
        raise RuntimeError("fake widget API server did not become reachable in time")

    def stop(self, timeout: float = 10.0) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=timeout)

    def reset(self) -> None:
        reset_state()

    def set_tenant_isolation_enabled(self, enabled: bool) -> None:
        set_tenant_isolation_enabled(enabled)

    def set_false_success_update(self, enabled: bool) -> None:
        set_false_success_update(enabled)
