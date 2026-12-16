"""`qa onboard` must turn every reachable failure into its own clear message,
never fall through to the generic top-level "unexpected ... this is probably
a Govi Testing Engine bug" handler."""

from vqa.cli import main


def test_onboard_reports_a_clear_message_for_a_non_utf8_local_file(tmp_path, capsys):
    """A local file that exists but isn't readable as a spec (here: not valid
    UTF-8) makes `fetch_spec` raise QuickstartError. That must be caught by
    _cmd_onboard's own try/except alongside OnboardingInputError, not escape
    to the generic handler in main()."""
    bad_file = tmp_path / "openapi.json"
    bad_file.write_bytes(b"\xff\xfe\x00not valid utf-8 \x80\x81")

    code = main(["onboard", str(bad_file), "--dir", str(tmp_path / "proj")])

    out = capsys.readouterr().out
    assert code == 1
    assert "Could not onboard:" in out
    assert "UTF-8" in out
    assert "unexpected" not in out.lower()


def test_onboard_still_reports_a_clear_message_for_a_genuinely_invalid_source(tmp_path, capsys):
    """Regression guard: the pre-existing OnboardingInputError path (e.g. a
    control character in the source) must still work exactly as before."""
    code = main(["onboard", "not\x00a-valid-source", "--dir", str(tmp_path / "proj")])

    out = capsys.readouterr().out
    assert code == 1
    assert "Could not onboard:" in out
