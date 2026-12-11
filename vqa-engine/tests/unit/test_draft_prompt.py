"""prompt.py -- the step vocabulary in the system prompt must stay in sync
with vqa.ui.steps (it's generated from it, not hand-copied), and the user
content blocks must route each file kind to the right content-block type."""

from vqa.draft.context import ContextFile
from vqa.draft.prompt import build_system_prompt, build_user_content, describe_existing_coverage
from vqa.ui.steps import ACTIONS


def test_system_prompt_lists_every_real_step_action():
    system = build_system_prompt("")
    for action in ACTIONS:
        assert f"`{action}`" in system


def test_system_prompt_is_generated_from_the_live_actions_list(monkeypatch):
    # Proves the step reference is generated at call time from vqa.ui.steps,
    # not a hand-copied string that could drift out of sync.
    import vqa.draft.prompt as prompt_mod

    assert "made_up_action_for_test" not in build_system_prompt("")
    monkeypatch.setattr(prompt_mod, "ACTIONS", prompt_mod.ACTIONS + ("made_up_action_for_test",))
    assert "made_up_action_for_test" in prompt_mod.build_system_prompt("")


def test_describe_existing_coverage_empty():
    assert describe_existing_coverage([], []) == ""


def test_describe_existing_coverage_lists_pages_and_cases():
    text = describe_existing_coverage(["/", "/clean"], ["refund window matches the knowledge base"])
    assert "/clean" in text
    assert "refund window matches the knowledge base" in text


def test_user_content_starts_with_the_ticket():
    blocks = build_user_content("fix the login bug", [])
    assert blocks[0]["type"] == "text"
    assert "fix the login bug" in blocks[0]["text"]


def test_user_content_routes_pdf_to_a_document_block():
    f = ContextFile(path=__file__ and __import__("pathlib").Path("spec.pdf"), kind="pdf", size_bytes=10)
    f.pdf_b64 = "AAAA"
    blocks = build_user_content("t", [f])
    doc_blocks = [b for b in blocks if b.get("type") == "document"]
    assert len(doc_blocks) == 1
    assert doc_blocks[0]["source"]["media_type"] == "application/pdf"
    assert doc_blocks[0]["source"]["data"] == "AAAA"


def test_user_content_routes_image_to_an_image_block():
    from pathlib import Path

    f = ContextFile(path=Path("shot.png"), kind="image", size_bytes=10)
    f.image_b64 = "BBBB"
    f.image_media_type = "image/png"
    blocks = build_user_content("t", [f])
    img_blocks = [b for b in blocks if b.get("type") == "image"]
    assert len(img_blocks) == 1
    assert img_blocks[0]["source"]["media_type"] == "image/png"


def test_user_content_inlines_text_and_data_files():
    from pathlib import Path

    f = ContextFile(path=Path("sample.csv"), kind="data", size_bytes=10)
    f.text = "id,name\n1,alice"
    blocks = build_user_content("t", [f])
    text_blocks = [b["text"] for b in blocks if b.get("type") == "text"]
    assert any("id,name" in t for t in text_blocks)


def test_user_content_surfaces_unreadable_files_instead_of_silently_dropping_them():
    from pathlib import Path

    f = ContextFile(path=Path("broken.pdf"), kind="pdf", size_bytes=10, error="too big")
    blocks = build_user_content("t", [f])
    text = " ".join(b["text"] for b in blocks if b.get("type") == "text")
    assert "broken.pdf" in text and "too big" in text
