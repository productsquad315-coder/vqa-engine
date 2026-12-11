"""context.py -- the secret-scrubbing shared by every AI-assisted code path
in `vqa.draft`. This engine has no ticket/attachment-reading flow (that
belongs to UI test case drafting, which this REST-only product does not
have), so this module -- and this test file -- cover `scrub_secrets` only.
"""

from vqa.draft.context import scrub_secrets


def test_scrub_secrets_preserves_a_generic_placeholder_shape_hint():
    """`Authorization: Bearer <token>` / `X-Api-Key: ${secret:NAME}` are
    exactly the no-real-value template shapes this engine (and the
    draft-setup model prompt) asks for on purpose -- scrubbing must not
    mangle the placeholder itself into an uninformative REDACTED, or the
    legitimate output disappears along with the secret that was never there."""
    assert scrub_secrets("Authorization: Bearer <token>") == "Authorization: Bearer <token>"
    assert scrub_secrets("X-Session-Token: <value>") == "X-Session-Token: <value>"
    assert scrub_secrets("X-Api-Key: ${secret:API_KEY}") == "X-Api-Key: ${secret:API_KEY}"


def test_scrub_secrets_still_redacts_a_real_credential_shaped_value():
    # Must not regress: a genuine secret-shaped value is still caught.
    redacted = scrub_secrets("Authorization: Bearer sk-ABCDEFGHIJKLMNOPQRSTUVWX")
    assert "sk-ABCDEFGHIJKLMNOPQRSTUVWX" not in redacted
    assert "REDACTED" in redacted
    redacted = scrub_secrets("password: hunter2")
    assert "hunter2" not in redacted and "REDACTED" in redacted


def test_scrub_secrets_does_not_mangle_a_verbose_non_secret_explanation():
    text = (
        "This requires a browser redirect because the authorizationCode flow "
        "needs user interaction before any token is issued, so a header alone "
        "cannot satisfy it."
    )
    assert scrub_secrets(text) == text


def test_scrub_secrets_leaves_a_path_or_url_with_a_query_string_alone():
    assert scrub_secrets("/usr/local/var/log/widget-service/output.log") == "/usr/local/var/log/widget-service/output.log"
    url = "see https://api.example.com/v1/widgets?id=123 for details"
    assert scrub_secrets(url) == url


def test_scrub_secrets_masks_a_known_literal_secret_value():
    redacted = scrub_secrets("some header carries abcd1234efgh in it", known=("abcd1234efgh",))
    assert "abcd1234efgh" not in redacted
    assert "REDACTED" in redacted
