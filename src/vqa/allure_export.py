"""Export Govi Testing Engine's normalized results into Allure's open result-file format."""
from __future__ import annotations

import hashlib
import json
import platform
import uuid
from pathlib import Path

from .atomic_io import write_json_atomic, write_text_atomic
from .run_bundle import verify_run_manifest

_STATUS = {"Pass": "passed", "Fail": "failed", "Blocked": "skipped", "Not Executed": "skipped", "EngineError": "broken"}

def _id(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()

def _remove_earlier_vqa_results(out_dir: Path) -> None:
    """Drop result files an earlier Govi Testing Engine export left behind, so a test that is
    no longer in this run cannot be reported as if it were. Allure result
    folders are shared between tools, so only files labelled framework=vqa go."""
    for path in out_dir.glob("*-result.json"):
        try:
            labels = json.loads(path.read_text(encoding="utf-8")).get("labels", [])
        except (OSError, ValueError, AttributeError):
            continue
        if {"name": "framework", "value": "vqa"} in labels:
            path.unlink()


def export_allure(run_dir: Path, out_dir: Path) -> int:
    run_dir, out_dir = Path(run_dir).resolve(), Path(out_dir).resolve()
    if out_dir.is_relative_to(run_dir):
        raise ValueError("Allure output must be outside the verified run directory")
    verification = verify_run_manifest(run_dir)
    if not verification.valid:
        raise ValueError("run bundle failed verification: " + "; ".join(verification.messages))
    data = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))
    manifest = json.loads((run_dir / "run-manifest.json").read_text(encoding="utf-8"))
    if out_dir.exists() and not out_dir.is_dir():
        raise ValueError(f"Allure output {out_dir} is a file; give a folder")
    out_dir.mkdir(parents=True, exist_ok=True)
    _remove_earlier_vqa_results(out_dir)
    for result in data["results"]:
        test_id = result["test_id"]
        elapsed = int(result.get("elapsed_ms") or 0)
        token = str(uuid.uuid5(uuid.NAMESPACE_URL, "vqa:" + test_id))
        payload = {"uuid": token, "historyId": _id(test_id), "testCaseId": _id(test_id), "name": test_id, "fullName": "vqa." + test_id, "status": _STATUS.get(result["status"], "unknown"), "stage": "finished", "start": 0, "stop": elapsed, "statusDetails": {"message": result.get("error") or ""}, "labels": [{"name": "framework", "value": "vqa"}, {"name": "suite", "value": result.get("rule", "Govi Testing Engine")}, {"name": "environment", "value": manifest.get("environment", "")}]}
        write_json_atomic(out_dir / f"{token}-result.json", payload, indent=None)
    write_text_atomic(out_dir / "environment.properties", f"vqa.environment={manifest.get('environment', '')}\nos.platform={platform.platform()}\n")
    return len(data["results"])
