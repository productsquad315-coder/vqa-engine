"""Parent-side runner for the hostile-input corpus (see input_probe_worker.py)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

WORKER = Path(__file__).with_name("input_probe_worker.py")
SRC = Path(__file__).resolve().parents[2] / "src"


def run_probe(mode: str, target: Path, *, timeout: float = 20.0, max_mb: int = 1500) -> dict:
    env = {**os.environ, "PYTHONPATH": str(SRC), "VQA_PROBE_MAX_MB": str(max_mb), "PYTHONIOENCODING": "utf-8"}
    try:
        proc = subprocess.run(
            [sys.executable, str(WORKER), mode, str(target)],
            capture_output=True, text=True, timeout=timeout, env=env, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return {"verdict": "timeout"}
    lines = [line for line in proc.stdout.splitlines() if line.startswith("{")]
    if not lines:
        return {"verdict": "crash", "type": "NoVerdict", "message": (proc.stderr or "")[-500:]}
    return json.loads(lines[-1])
