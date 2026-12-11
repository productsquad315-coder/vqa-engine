"""Runs ONE hostile-input scenario in an isolated process and prints a JSON verdict.

Usage: python input_probe_worker.py <mode> <path>
Modes: contract (load a spec), project (load + plan a project dir).

A watchdog thread kills the process if its working set passes MAX_MB, so a
memory blow-up in the code under test cannot take the machine down. Exit
codes: 0 verdict printed, 97 memory cap hit.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import time
import traceback

MAX_MB = int(os.environ.get("VQA_PROBE_MAX_MB", "1500"))


def _working_set_mb() -> float:
    if os.name != "nt":
        try:
            import resource

            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        except Exception:
            return 0.0

    class Counters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_size_t) for n in (
            "cb", "PageFaultCount", "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
            "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
            "PagefileUsage", "PeakPagefileUsage")]

    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    handle = ctypes.windll.kernel32.GetCurrentProcess()
    ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(handle), ctypes.byref(counters), counters.cb)
    return counters.PeakWorkingSetSize / (1024 * 1024)


def _watchdog() -> None:
    while True:
        if _working_set_mb() > MAX_MB:
            sys.stdout.write(json.dumps({"verdict": "memory_cap", "mb": _working_set_mb()}) + "\n")
            sys.stdout.flush()
            os._exit(97)
        time.sleep(0.05)


def main() -> int:
    mode, target = sys.argv[1], sys.argv[2]
    threading.Thread(target=_watchdog, daemon=True).start()
    started = time.perf_counter()
    out: dict = {"verdict": "ok"}
    try:
        if mode == "contract":
            from vqa.contract import load_contract

            contract = load_contract(target)
            out["operations"] = len(contract.operations)
        elif mode == "project":
            from vqa.config.errors import ConfigValidationError
            from vqa.config.loader import load_qa_project
            from vqa.plan import build_plan

            try:
                project = load_qa_project(target, allow_unresolved_secrets=True)
                plan = build_plan(project)
                out["tests"] = len(plan.tests) if hasattr(plan, "tests") else -1
            except ConfigValidationError as exc:
                out["verdict"] = "config_error"
                out["errors"] = [str(e) for e in exc.errors][:20]
        else:
            raise SystemExit(f"unknown mode {mode}")
    except BaseException as exc:  # noqa: BLE001 - the whole point is classifying escapes
        if type(exc).__name__ == "SpecLoadError":
            out = {"verdict": "spec_error", "message": str(exc)[:2000]}
        else:
            out = {"verdict": "crash", "type": type(exc).__name__, "message": str(exc)[:500], "trace": traceback.format_exc()[-1500:]}
    out["seconds"] = round(time.perf_counter() - started, 2)
    out["peak_mb"] = round(_working_set_mb())
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
