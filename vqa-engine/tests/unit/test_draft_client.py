"""client.py -- the one place that calls a model. Every test here mocks the
Anthropic SDK; nothing in this file makes a real network call or spends
anything."""

from types import SimpleNamespace

import pytest

import vqa.draft.client as client_mod
from vqa.draft.client import DraftModelError, draft, estimate_cost
from vqa.draft.schema import DraftResponse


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


def _valid_draft_response():
    return DraftResponse(
        tier="1_full", tier_reason="r", acceptance_criteria=["a"],
        assumptions=[], blocking_questions=[], scenarios=[], cases=[],
    )


def test_draft_returns_the_parsed_output_on_success(monkeypatch):
    parsed = _valid_draft_response()
    messages = SimpleNamespace(parse=lambda **kw: _response(parsed=parsed))
    _fake_client(monkeypatch, messages)
    result = draft("claude-opus-5-5", "sys", [])
    assert result is parsed


def test_draft_raises_a_clear_error_on_refusal(monkeypatch):
    messages = SimpleNamespace(
        parse=lambda **kw: _response(stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"))
    )
    _fake_client(monkeypatch, messages)
    with pytest.raises(DraftModelError, match="declined"):
        draft("claude-opus-5-5", "sys", [])


def test_draft_raises_when_no_parsed_output_came_back(monkeypatch):
    messages = SimpleNamespace(parse=lambda **kw: _response(parsed=None, stop_reason="max_tokens"))
    _fake_client(monkeypatch, messages)
    with pytest.raises(DraftModelError, match="max_tokens"):
        draft("claude-opus-5-5", "sys", [])


def test_draft_wraps_a_not_found_error(monkeypatch):
    import anthropic
    import httpx2

    def boom(**kw):
        request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
        response = httpx2.Response(status_code=404, request=request)
        raise anthropic.NotFoundError("no such model", response=response, body=None)

    _fake_client(monkeypatch, SimpleNamespace(parse=boom))
    with pytest.raises(DraftModelError, match="not found"):
        draft("nonexistent-model", "sys", [])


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
