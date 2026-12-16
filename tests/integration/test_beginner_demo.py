"""The 20-second first run, proven end to end against real localhost servers."""

from __future__ import annotations

import json

from vqa.cli import main
from vqa.demo.api import OPENAPI, DemoServer


def test_the_demo_finds_all_four_planted_bugs_cleans_up_and_exits_zero(tmp_path, capsys):
    code = main(["demo", "--dir", str(tmp_path / "demo")])

    out = capsys.readouterr().out
    assert code == 0, out
    runs = sorted((tmp_path / "demo" / "runs").iterdir())
    assert len(runs) == 1
    findings = json.loads((runs[0] / "findings.json").read_text(encoding="utf-8"))["findings"]
    titles = " | ".join(f["title"] for f in findings)

    assert "DELETE /widgets/{widget_id}: authentication requirement was not enforced" in titles   # bug 3
    assert "GET /widgets/{widget_id}" in titles and "'integer'" in titles                        # bug 2
    assert "POST /widgets: malformed input caused HTTP 500" in titles                            # bug 4
    assert any(f["endpoint"] == "POST /widgets" and "accepted" in f["observed_behavior"] for f in findings)  # bug 1
    assert json.loads((runs[0] / "resource-integrity.json").read_text(encoding="utf-8"))["passed"] is True
    assert "Govi Testing Engine found" in out and "The 4 planted bugs" in out and "qa try" in out


def test_try_is_read_only_proven_by_a_server_that_records_every_write(tmp_path, capsys):
    spec = tmp_path / "widgets.json"
    spec.write_text(json.dumps(OPENAPI), encoding="utf-8")
    with DemoServer() as server:
        code = main(["try", str(spec), "--url", server.url, "--dir", str(tmp_path / "t")])

        assert server.widgets == {}   # no POST ever created a widget, so nothing was written

    out = capsys.readouterr().out
    assert code == 0, out
    assert "Running read-only checks" in out and "Full report:" in out and "qa open" in out
    assert "blocked" in out   # writes are off, so the checks that need one are Blocked, not failed
