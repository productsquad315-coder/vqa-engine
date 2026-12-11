"""Runs the fake Petstore in a background thread on a free localhost port."""

from __future__ import annotations

import socket
import threading
import time

import httpx
import uvicorn

from . import app as petstore


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class PetstoreServer:
    def __init__(self):
        petstore.reset_state()
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}/v2"
        config = uvicorn.Config(petstore.app, host="127.0.0.1", port=self.port, log_level="warning")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self, timeout: float = 10.0) -> None:
        self._thread.start()
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                httpx.get(f"{self.base_url}/store/inventory", timeout=0.5)
                return
            except httpx.HTTPError:
                time.sleep(0.02)
        raise RuntimeError("fake petstore did not become reachable in time")

    def stop(self, timeout: float = 10.0) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=timeout)

    # The store is read directly, bypassing HTTP: this is the ground truth.
    @property
    def pets(self) -> dict:
        return petstore.pets

    @property
    def orders(self) -> dict:
        return petstore.orders

    def set_fault(self, **faults: bool) -> None:
        unknown = set(faults) - set(petstore.faults)
        assert not unknown, unknown
        petstore.faults.update(faults)
