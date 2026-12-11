"""client.py -- the one place that calls a model. Every test here mocks the
Anthropic SDK; nothing in this file makes a real network call or spends
anything.

This engine's only caller is `qa draft-setup`, which always passes its own
`output_format` (`vqa.draft.resources_schema.ResourcesDraftResponse`) --
there is no UI-case `DraftResponse` default here, so every test below passes
an explicit pydantic model to exercise the exact same call shape.
"""

from types import SimpleNamespace

import pytest
from pydantic import BaseModel

import vqa.draft.client as client_mod
from vqa.draft.client import DraftModelError, draft, estimate_cost


class _Shape(BaseModel):
    value: str


def _fake_client(monkeypatch, messages_ns):
    fake = SimpleNamespace(messages=messages_ns)
    monkeypatch.setattr(client_mod, "_client", lambda: fake)


def test_estimate_cost_reports_tokens_and_dollars(monkeypatch):
    messages = SimpleNamespace(count_tokens=lambda **kw: SimpleNamespace(input_tokens=10_000))
    _fake_client(monkeypatch, messages)
    cost = estimate_cost("claude-opus-5-5", "sys", [{"type": "text", "text": "hi"}])
    assert cost.input_tokens == 10_000
    assert cost.estimated_input_cost_usd == pytest.approx(10_000 * 4.00 / 1_000_000)
    assert "$" in cost.describe()


def test_estimate_cost_handles_an_unlisted_model_without_a_dollar_figure(monkeypatch):
    messages = SimpleNamespace(count_tokens=lambda **kw: SimpleNamespace(input_tokens=500))
    _fake_client(monkeypatch, messages)
    cost = estimate_cost("some-future-model", "sys", [])
    assert cost.estimated_input_cost_usd is None
    assert "unknown" in cost.describe()


def _response(parsed=None, stop_reason="end_turn", stop_details=None):
    return SimpleNamespace(parsed_output=parsed, stop_reason=stop_reason, stop_details=stop_details)


def test_draft_returns_the_parsed_output_on_success(monkeypatch):
    parsed = _Shape(value="ok")
    messages = SimpleNamespace(parse=lambda **kw: _response(parsed=parsed))
    _fake_client(monkeypatch, messages)
    result = draft("claude-opus-5-5", "sys", [], output_format=_Shape)
    assert result is parsed


def test_draft_passes_through_whatever_output_format_the_caller_gives(monkeypatch):
    """`qa draft-setup` is this engine's only caller and always passes its
    own pydantic model (resources.yaml fixture/auth resolutions) -- the
    request/consent/error-handling here is shared infrastructure, not tied
    to one output shape."""
    captured = {}

    def fake_parse(**kw):
        captured["output_format"] = kw["output_format"]
        return _response(parsed=_Shape(value="ok"))

    _fake_client(monkeypatch, SimpleNamespace(parse=fake_parse))
    result = draft("claude-opus-5-5", "sys", [], output_format=_Shape)
    assert isinstance(result, _Shape)
    assert result.value == "ok"
    assert captured["output_format"] is _Shape


def test_draft_raises_a_clear_error_on_refusal(monkeypatch):
    messages = SimpleNamespace(
        parse=lambda **kw: _response(stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"))
    )
    _fake_client(monkeypatch, messages)
    with pytest.raises(DraftModelError, match="declined"):
        draft("claude-opus-5-5", "sys", [], output_format=_Shape)


def test_draft_raises_when_no_parsed_output_came_back(monkeypatch):
    messages = SimpleNamespace(parse=lambda **kw: _response(parsed=None, stop_reason="max_tokens"))
    _fake_client(monkeypatch, messages)
    with pytest.raises(DraftModelError, match="max_tokens"):
        draft("claude-opus-5-5", "sys", [], output_format=_Shape)


def test_draft_wraps_a_not_found_error(monkeypatch):
    import anthropic
    import httpx2

    def boom(**kw):
        request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx2.Response(status_code=404, request=request)
        raise anthropic.NotFoundError("no such model", response=response, body=None)

    _fake_client(monkeypatch, SimpleNamespace(parse=boom))
    with pytest.raises(DraftModelError, match="not found"):
        draft("nonexistent-model", "sys", [], output_format=_Shape)


def test_client_missing_sdk_gives_an_actionable_message(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "anthropic":
            raise ImportError("no module named anthropic")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(DraftModelError, match="pip install"):
        client_mod._client()


_NO_AUTH = TypeError("Could not resolve authentication method. Expected one of api_key, auth_token, or credentials to be set.")


def test_missing_credentials_is_a_clear_error_not_a_raw_typeerror(monkeypatch):
    # The SDK builds its client lazily and only raises this TypeError on the
    # first request, so estimate_cost/draft must translate it themselves.
    def boom(**kw):
        raise _NO_AUTH

    _fake_client(monkeypatch, SimpleNamespace(count_tokens=boom, parse=boom))
    with pytest.raises(DraftModelError, match="ANTHROPIC_API_KEY"):
        estimate_cost("claude-opus-5-5", "sys", [])
    with pytest.raises(DraftModelError, match="ANTHROPIC_API_KEY"):
        draft("claude-opus-5-5", "sys", [], output_format=_Shape)


def test_an_unrelated_typeerror_is_not_swallowed(monkeypatch):
    def boom(**kw):
        raise TypeError("something else entirely")

    _fake_client(monkeypatch, SimpleNamespace(count_tokens=boom))
    with pytest.raises(TypeError, match="something else"):
        estimate_cost("claude-opus-5-5", "sys", [])
