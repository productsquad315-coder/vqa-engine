"""Starts the demo Widget API on http://127.0.0.1:8000 and keeps running
until you press Ctrl+C.

This is a small fake API (in-memory, resets every time you restart it) that
stands in for a real service, purely so you can see the whole QA engine
work end to end without needing access to a real project's API.

Run it from the vqa-engine folder:

    .venv\\Scripts\\python scripts\\run_demo_server.py      (Windows)
    .venv/bin/python scripts/run_demo_server.py             (macOS/Linux)

Leave this running in its own terminal window. Open a SECOND terminal for
the qa lint / qa plan / qa run commands described in the QA Engineer Guide.
"""

import sys
from pathlib import Path

# tests/integration/fake_widget_api is a normal Python package; this just
# makes it importable without installing the test extras as a real package.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests" / "integration"))

import uvicorn  # noqa: E402

from fake_widget_api.app import app  # noqa: E402

if __name__ == "__main__":
    print("Demo Widget API starting at http://127.0.0.1:8000")
    print("API key for this demo: test-secret-value")
    print("Press Ctrl+C to stop.")
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="info")
