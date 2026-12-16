"""Running bare `qa` (no subcommand) shows the Govi Testing Engine banner/start-guide
instead of argparse's default usage error -- a first-run user typing just
`qa` should land on "what is this," not a wall of usage text."""

from vqa.cli import main


def test_bare_invocation_shows_the_banner_and_exits_cleanly(capsys):
    exit_code = main([])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "Govi Testing Engine" in captured.out
    assert "DETERMINISTIC QUALITY ENGINE" in captured.out
    assert "Pilot" in captured.out
    assert "qa run ." in captured.out  # the start guide
    assert "\x1b[" not in captured.out  # captured/CI output stays copyable


def test_quickstart_shows_the_same_safe_first_run_sequence(capsys):
    exit_code = main(["quickstart"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "qa check ." in captured.out
    assert "qa verify-run runs/..." in captured.out


def test_top_level_help_points_to_the_pilot_flow(capsys):
    try:
        main(["--help"])
    except SystemExit as exc:
        assert exc.code == 0
    captured = capsys.readouterr()
    assert "Pilot flow:" in captured.out
    assert "quickstart" in captured.out


def test_a_real_subcommand_still_works_normally(tmp_path, capsys):
    exit_code = main(["lint", str(tmp_path)])
    captured = capsys.readouterr()
    assert exit_code == 1  # no qa.yaml in an empty tmp_path
    assert "DETERMINISTIC QUALITY ENGINE" not in captured.out  # banner does NOT leak into normal command output
