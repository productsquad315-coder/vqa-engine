"""The one place in this engine that calls a model. Imports `anthropic`
lazily (inside functions, not at module load) so every other command stays
free of the dependency -- `qa lint`/`plan`/`run`/`describe`/`suggest-fixtures`
never import this module at all, and `qa draft-setup` itself only pays for
the import when it actually runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, TypeVar

ModelT = TypeVar("ModelT")

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_MAX_TOKENS = 16000

# Per-million-token list prices, for the pre-call cost disclosure only --
# never used to decide anything, just to print a number before spending it.
# A model not listed here still works; the disclosure just omits the dollar
# figure rather than guessing.
_INPUT_PRICE_PER_MTOK: dict[str, float] = {
    "claude-opus-5-5": 4.00,
    "claude-opus-5": 5.00,
    "claude-sonnet-5-5": 2.00,
    "claude-sonnet-5": 2.00,
    "claude-haiku-4-5": 1.00,
}


class DraftModelError(Exception):
    """A clear, already-explained failure -- cli.py prints `str(exc)` and
    stops, same as every other error type in this engine."""


@dataclass
class CostEstimate:
    model: str
    input_tokens: int
    estimated_input_cost_usd: Optional[float]

    def describe(self) -> str:
        if self.estimated_input_cost_usd is None:
            return f"{self.input_tokens:,} input tokens (no list price on file for {self.model!r} -- cost unknown)"
        return f"{self.input_tokens:,} input tokens, ~${self.estimated_input_cost_usd:.3f} for input alone (output is extra, model: {self.model})"


_NO_CREDENTIALS = (
    "no Anthropic credentials found. Set ANTHROPIC_API_KEY (or run `ant auth login`) and try again. "
    "Nothing was sent and nothing was written."
)


def _is_missing_credentials(exc: TypeError) -> bool:
    # The SDK builds its client lazily and only raises this TypeError when the
    # first request is about to go out without any auth configured.
    return "authentication method" in str(exc)


def _client():
    try:
        import anthropic
    except ImportError as exc:
        raise DraftModelError(
            "`qa draft-setup` needs the `anthropic` package. Install it with: pip install \"vqa-engine[draft]\""
        ) from exc
    try:
        return anthropic.Anthropic()
    except anthropic.AnthropicError as exc:
        raise DraftModelError(
            f"could not set up the Anthropic client: {exc}. Set ANTHROPIC_API_KEY, or run `ant auth login`."
        ) from exc


def estimate_cost(model: str, system: str, user_content: list[dict[str, Any]]) -> CostEstimate:
    """One count_tokens call -- itself free -- so the real call's cost is
    disclosed before it happens, not after."""
    client = _client()
    import anthropic

    try:
        count = client.messages.count_tokens(
            model=model, system=system, messages=[{"role": "user", "content": user_content}]
        )
    except anthropic.APIError as exc:
        raise DraftModelError(f"could not estimate cost: {exc}") from exc
    except TypeError as exc:
        if _is_missing_credentials(exc):
            raise DraftModelError(_NO_CREDENTIALS) from exc
        raise
    price = _INPUT_PRICE_PER_MTOK.get(model)
    cost = (count.input_tokens * price / 1_000_000) if price is not None else None
    return CostEstimate(model=model, input_tokens=count.input_tokens, estimated_input_cost_usd=cost)


def draft(
    model: str, system: str, user_content: list[dict[str, Any]], max_tokens: int = DEFAULT_MAX_TOKENS,
    *, output_format: type[ModelT],
) -> ModelT:
    """The one real call. Raises DraftModelError with a message already
    written for a terminal, never a raw SDK traceback.

    ``output_format`` is the pydantic model the response must parse into --
    this engine has only one caller (`qa draft-setup`, which drafts
    resources.yaml fixture/auth resolutions via `ResourcesDraftResponse`),
    but the request/consent/error-handling machinery here is written as
    shared infrastructure, not tied to that one output shape."""
    client = _client()
    import anthropic

    try:
        response = client.messages.parse(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user_content}],
            output_format=output_format,
        )
    except anthropic.NotFoundError as exc:
        raise DraftModelError(f"model {model!r} not found: {exc}") from exc
    except anthropic.RateLimitError as exc:
        retry_after = exc.response.headers.get("retry-after", "a while") if exc.response is not None else "a while"
        raise DraftModelError(f"rate limited by the API -- retry after {retry_after}") from exc
    except anthropic.APIStatusError as exc:
        raise DraftModelError(f"API error ({exc.status_code}): {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise DraftModelError(f"could not reach the Anthropic API: {exc}") from exc
    except TypeError as exc:
        if _is_missing_credentials(exc):
            raise DraftModelError(_NO_CREDENTIALS) from exc
        raise

    if response.stop_reason == "refusal":
        category = getattr(response.stop_details, "category", None) if response.stop_details else None
        raise DraftModelError(f"the model declined this request (category: {category or 'unspecified'})")
    if response.parsed_output is None:
        raise DraftModelError(f"the model did not return a usable draft (stop_reason: {response.stop_reason})")
    return response.parsed_output
