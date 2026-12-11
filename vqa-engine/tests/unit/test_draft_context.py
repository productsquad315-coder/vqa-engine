"""context.py -- collecting and reading `qa draft`'s inputs. No network, no
model: this is pure file I/O, which is what lets the CLI show "here's what
will be read" before anything is sent anywhere."""

from vqa.draft.context import classify, collect, read


def test_classify_recognizes_every_supported_kind():
    assert classify_of("ticket.md") == "text"
    assert classify_of("data.csv") == "data"
    assert classify_of("spec.pdf") == "pdf"
    assert classify_of("doc.docx") == "docx"
    assert classify_of("shot.png") == "image"
    assert classify_of("archive.zip") == "unsupported"


def classify_of(name):
    from pathlib import Path

    return classify(Path(name))


def test_collect_reads_a_single_file(tmp_path):
    f = tmp_path / "ticket.md"
    f.write_text("do the thing", encoding="utf-8")
    files = collect([f])
    assert len(files) == 1
    assert files[0].kind == "text" and files[0].size_bytes > 0


def test_collect_expands_a_directory_recursively_and_skips_noise(tmp_path):
    (tmp_path / "a.md").write_text("a", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.csv").write_text("b", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("noise", encoding="utf-8")
    (tmp_path / ".hidden.md").write_text("noise", encoding="utf-8")

    files = collect([tmp_path])
    names = {f.path.name for f in files}
    assert names == {"a.md", "b.csv"}


def test_collect_deduplicates_overlapping_paths(tmp_path):
    f = tmp_path / "a.md"
    f.write_text("a", encoding="utf-8")
    files = collect([f, tmp_path])  # the file is also inside the directory
    assert len(files) == 1


def test_collect_raises_a_clear_error_for_a_missing_path(tmp_path):
    import pytest

    with pytest.raises(FileNotFoundError):
        collect([tmp_path / "nope"])


def test_read_text_file_fills_text(tmp_path):
    f = tmp_path / "ticket.md"
    f.write_text("acceptance: the button works", encoding="utf-8")
    [cf] = collect([f])
    read(cf)
    assert cf.readable
    assert "acceptance" in cf.text
    assert not cf.truncated


def test_read_truncates_a_huge_text_file_without_losing_the_fact_it_did(tmp_path):
    import vqa.draft.context as context_mod

    f = tmp_path / "huge.md"
    f.write_text("x" * (context_mod.MAX_TEXT_CHARS + 500), encoding="utf-8")
    [cf] = collect([f])
    read(cf)
    assert cf.truncated
    assert len(cf.text) == context_mod.MAX_TEXT_CHARS


def test_read_image_fills_base64_and_media_type(tmp_path):
    f = tmp_path / "shot.png"
    f.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 20)
    [cf] = collect([f])
    read(cf)
    assert cf.readable
    assert cf.image_media_type == "image/png"
    assert cf.image_b64


def test_read_docx_extracts_paragraph_text(tmp_path):
    import docx

    doc = docx.Document()
    doc.add_paragraph("The login button must be disabled while loading.")
    f = tmp_path / "spec.docx"
    doc.save(str(f))

    [cf] = collect([f])
    read(cf)
    assert cf.readable
    assert "login button" in cf.text


def test_read_unsupported_file_sets_error_not_an_exception(tmp_path):
    f = tmp_path / "archive.zip"
    f.write_bytes(b"PK\x03\x04")
    [cf] = collect([f])
    read(cf)
    assert not cf.readable
    assert "unsupported" in cf.error


def test_read_never_raises_even_on_garbage_bytes(tmp_path):
    # pypdf is lenient about malformed headers (it warns, not raises), so this
    # exercises the "page count couldn't be determined" fallback path rather
    # than a hard rejection -- the real point of the test is that read()
    # itself never raises, whatever garbage it's handed.
    f = tmp_path / "broken.pdf"
    f.write_bytes(b"not actually a pdf")
    [cf] = collect([f])
    read(cf)  # must not raise
    assert cf.pdf_pages is None


def test_read_rejects_a_pdf_over_the_page_limit(tmp_path, monkeypatch):
    import vqa.draft.context as context_mod

    monkeypatch.setattr(context_mod, "MAX_PDF_PAGES", 1)

    import pypdf

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.add_blank_page(width=72, height=72)
    f = tmp_path / "two_pages.pdf"
    with open(f, "wb") as fh:
        writer.write(fh)

    [cf] = collect([f])
    read(cf)
    assert not cf.readable
    assert "page" in cf.error
