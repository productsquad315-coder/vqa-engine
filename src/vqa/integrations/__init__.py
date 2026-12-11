"""Adapters for opt-in external QA engines."""

from .runner import (
    IntegrationRun,
    command_available,
    parse_junit,
    parse_k6_summary,
    parse_playwright_json,
    parse_sarif,
    parse_zap_json,
    run_integration,
    run_integrations,
)
from .protocols import (
    ADAPTER_SCHEMA_VERSION,
    normalize_asyncapi_results,
    normalize_grpc_results,
    normalize_message_contract_results,
    normalize_pact_results,
)

__all__ = [
    "IntegrationRun",
    "command_available",
    "parse_junit",
    "parse_k6_summary",
    "parse_playwright_json",
    "parse_sarif",
    "parse_zap_json",
    "run_integration",
    "run_integrations",
    "ADAPTER_SCHEMA_VERSION",
    "normalize_asyncapi_results",
    "normalize_grpc_results",
    "normalize_message_contract_results",
    "normalize_pact_results",
]
