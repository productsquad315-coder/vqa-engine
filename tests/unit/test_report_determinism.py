"""Identical results must give identical bytes, whatever the hash seed or clock."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import textwrap
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "helpers"))
import synthetic_results as synth  # noqa: E402

STAMP = datetime(2026, 3, 4, 5, 6, 8, tzinfo=timezone.utc)

_SCRIPT = textwrap.dedent(
    """
    import hashlib, json, sys
    from datetime import datetime, timezone
    from pathlib import Path
    sys.path.insert(0, sys.argv[2])
    import synthetic_results as synth
    from vqa.findings import consolidate_findings, findings_to_json, findings_to_markdown
    from vqa.plan.coverage import OperationCoverage, write_operation_coverage
    from vqa.reporting.excel import write_report
    from vqa.run_bundle import write_run_manifest

    out = Path(sys.argv[1])
    rows = synth.generate_results(240)
    results = synth.write_results_file(out / "results.json", rows)
    findings = consolidate_findings(rows)
    (out / "findings.json").write_text(findings_to_json(findings), encoding="utf-8")
    (out / "findings.md").write_text(findings_to_markdown(findings), encoding="utf-8")
    write_operation_coverage(
        [OperationCoverage(f"op{i}", i, 0, 1, 1, 0, False, ("G1", "G2"), ("G3",)) for i in range(20)],
        out / "coverage.json",
    )
    write_report(results, out / "report.xlsx", timestamp=datetime(2026, 3, 4, 5, 6, 8, tzinfo=timezone.utc))
    write_run_manifest(out, environment="e", counts={"Pass": 1, "Fail": 2},
                       artifacts={"results": results}, vqa_version="0")
    print(json.dumps({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(out.iterdir())}))
    """
)


def _run(tmp_path: Path, seed: str, tag: str) -> dict[str, str]:
    out = tmp_path / tag
    out.mkdir()
    env = {**os.environ, "PYTHONHASHSEED": seed}
    env.pop("SOURCE_DATE_EPOCH", None)
    helpers = str(Path(__file__).resolve().parents[1] / "helpers")
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT, str(out), helpers],
        env=env, capture_output=True, text=True, timeout=300,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_outputs_do_not_depend_on_hash_seed(tmp_path):
    runs = {seed: _run(tmp_path, seed, f"seed{seed}") for seed in ("0", "1", "4242")}
    baseline = runs["0"]
    assert {"findings.json", "findings.md", "coverage.json", "report.xlsx", "run-manifest.json"} <= baseline.keys()
    for seed, digests in runs.items():
        assert digests == baseline, f"PYTHONHASHSEED={seed} changed: " + ", ".join(
            name for name in baseline if digests.get(name) != baseline[name]
        )


def test_xlsx_is_byte_identical_for_a_fixed_timestamp(tmp_path):
    from vqa.reporting.excel import write_report

    results = synth.write_results_file(tmp_path / "results.json", synth.generate_results(80))
    first = write_report(results, tmp_path / "a.xlsx", timestamp=STAMP)
    second = write_report(results, tmp_path / "b.xlsx", timestamp=STAMP)
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        assert {info.date_time[:3] for info in archive.infolist()} == {(2026, 3, 4)}
        core = archive.read("docProps/core.xml").decode()
    assert "2026-03-04T05:06:08" in core


def test_source_date_epoch_makes_the_xlsx_reproducible(tmp_path, monkeypatch):
    from vqa.reporting.excel import write_report

    results = synth.write_results_file(tmp_path / "results.json", synth.generate_results(40))
    monkeypatch.setenv("SOURCE_DATE_EPOCH", str(int(STAMP.timestamp())))
    first = write_report(results, tmp_path / "a.xlsx")
    second = write_report(results, tmp_path / "b.xlsx")
    assert first.read_bytes() == second.read_bytes()


def test_without_a_timestamp_the_workbook_still_opens_and_uses_the_clock(tmp_path, monkeypatch):
    from openpyxl import load_workbook

    from vqa.reporting.excel import write_report

    monkeypatch.delenv("SOURCE_DATE_EPOCH", raising=False)
    results = synth.write_results_file(tmp_path / "results.json", synth.generate_results(10))
    path = write_report(results, tmp_path / "r.xlsx")
    assert load_workbook(path).properties.modified.year >= 2026


def test_reproducible_save_keeps_the_visible_workbook(tmp_path):
    """Pinning the timestamp must not change a single cell."""
    from openpyxl import load_workbook

    from vqa.reporting.excel import write_report

    results = synth.write_results_file(tmp_path / "results.json", synth.generate_results(60))
    plain = load_workbook(write_report(results, tmp_path / "plain.xlsx"))
    pinned = load_workbook(write_report(results, tmp_path / "pinned.xlsx", timestamp=STAMP))
    assert plain.sheetnames == pinned.sheetnames
    for name in plain.sheetnames:
        left = [[c.value for c in row] for row in plain[name].iter_rows()]
        right = [[c.value for c in row] for row in pinned[name].iter_rows()]
        assert left == right


def test_findings_and_markdown_are_stable_across_input_order():
    from vqa.findings import consolidate_findings, findings_to_json, findings_to_markdown

    rows = synth.generate_results(150)
    forward = consolidate_findings(rows)
    backward = consolidate_findings(list(reversed(rows)))
    assert findings_to_json(forward) == findings_to_json(backward)
    assert findings_to_markdown(forward) == findings_to_markdown(backward)
    assert hashlib.sha256(findings_to_json(forward).encode()).hexdigest()
