"""`qa recon` through the real CLI parser, with the crawl itself mocked (no
real browser) -- this tests the wiring: output folder, report file, printed
summary -- not the crawl logic, which tests/integration/test_recon.py
covers against a real Chromium browser."""

from vqa.cli import main
from vqa.recon import PageInfo, ReconResult


def _fake_result(url):
    return ReconResult(
        start_url=url,
        max_pages=15,
        max_depth=2,
        pages=[PageInfo(url=url, depth=0, title="Home", status=200, screenshot_path="screenshots/00_root.png")],
    )


def test_qa_recon_writes_a_report_and_prints_the_next_step(tmp_path, monkeypatch, capsys):
    import vqa.cli as cli_mod

    monkeypatch.setattr(cli_mod.recon_module, "crawl", lambda url, out_dir, max_pages, max_depth: _fake_result(url))

    exit_code = main(["recon", "https://example.com/", "--project-dir", str(tmp_path)])
    assert exit_code == 0

    out = capsys.readouterr().out
    assert "1 page(s) crawled" in out
    assert "qa draft" in out and "--context" in out

    reports = list((tmp_path / "recon").glob("*/REPORT.md"))
    assert len(reports) == 1
    assert "https://example.com/" in reports[0].read_text(encoding="utf-8")


def test_qa_recon_passes_through_custom_limits(tmp_path, monkeypatch):
    import vqa.cli as cli_mod

    captured = {}

    def fake_crawl(url, out_dir, max_pages, max_depth):
        captured["max_pages"] = max_pages
        captured["max_depth"] = max_depth
        return _fake_result(url)

    monkeypatch.setattr(cli_mod.recon_module, "crawl", fake_crawl)
    main(["recon", "https://example.com/", "--project-dir", str(tmp_path), "--max-pages", "3", "--max-depth", "1"])
    assert captured == {"max_pages": 3, "max_depth": 1}
