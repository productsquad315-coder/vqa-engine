"""Running bare `qa` (no subcommand) shows the VQA banner/start-guide
instead of argparse's default usage error -- a first-run user typing just
`qa` should land on "what is this," not a wall of usage text."""

from vqa.cli import main


def test_bare_invocation_shows_the_banner_and_exits_cleanly(capsys):
    exit_code = main([])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "VQA" in captured.out
    assert "Yogalakshmi" in captured.out
    assert "qa run ." in captured.out  # the start guide


def test_a_real_subcommand_still_works_normally(tmp_path, capsys):
    exit_code = main(["lint", str(tmp_path)])
    captured = capsys.readouterr()
    assert exit_code == 1  # no qa.yaml in an empty tmp_path
    assert "VQA" not in captured.out  # banner does NOT leak into normal command output
