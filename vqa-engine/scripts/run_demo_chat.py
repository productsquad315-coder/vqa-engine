"""Starts the demo chat web app on http://127.0.0.1:8002 and keeps running
until you press Ctrl+C.

A small fake support chatbot (no AI model -- every answer comes from fixed
rules, with a few mistakes planted on purpose) with two pages:

    http://127.0.0.1:8002/        a page with deliberate accessibility/console problems
    http://127.0.0.1:8002/clean   a clean, accessible page

Run it from the vqa-engine folder:

    .venv\\Scripts\\python scripts\\run_demo_chat.py      (Windows)
    .venv/bin/python scripts/run_demo_chat.py             (macOS/Linux)

Leave it running in its own terminal, then in a SECOND terminal run the UI
checks against it:

    cd ..\\chat-qa-demo
    qa plan .
    qa run .
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests" / "integration"))

import uvicorn  # noqa: E402

from fake_chat_app.app import app  # noqa: E402

if __name__ == "__main__":
    print("Demo chat app starting at http://127.0.0.1:8002  (pages: /  and  /clean)")
    print("Press Ctrl+C to stop.")
    uvicorn.run(app, host="127.0.0.1", port=8002, log_level="info")
