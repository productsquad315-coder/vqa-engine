from __future__ import annotations

import pytest

from vqa.onboarding import (
    OnboardingInputError,
    OnboardingSourceKind,
    assess_onboarding_input,
    classify_onboarding_input,
)


@pytest.mark.parametrize(
    ("value", "content", "kind", "detected_from"),
    [
        ("contract.json", '{"openapi": "3.1.0", "paths": {}}', OnboardingSourceKind.API_CONTRACT, "content"),
        ("legacy.yml", "swagger: '2.0'\npaths: {}\n", OnboardingSourceKind.API_CONTRACT, "content"),
        ("https://staging.example.test/openapi.json", None, OnboardingSourceKind.API_CONTRACT, "url pattern"),
        ("api.yaml", None, OnboardingSourceKind.API_CONTRACT, "file name"),
        (r"C:\qa\openapi.yaml", None, OnboardingSourceKind.API_CONTRACT, "file name"),
    ],
)
def test_classifies_supported_onboarding_sources(value, content, kind, detected_from):
    source = classify_onboarding_input(value, content=content)

    assert source.kind is kind
    assert source.detected_from == detected_from


def test_application_url_without_a_contract_marker_is_refused():
    with pytest.raises(OnboardingInputError, match="could not identify"):
        classify_onboarding_input("https://staging.example.test/app")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("file:///tmp/openapi.yaml", r"http\(s\)"),
        ("https://name:secret@staging.example.test", "credentials"),
        ("unknown.txt", "could not identify"),
        ("", "Enter an OpenAPI/Swagger file or link"),
    ],
)
def test_refuses_unsafe_or_ambiguous_inputs_with_a_clear_message(value, message):
    with pytest.raises(OnboardingInputError, match=message):
        classify_onboarding_input(value)


@pytest.mark.parametrize(
    "content",
    [
        '{"hello": "world"}',
        "paths:\n  /orders: {}\n",
        b"\xff\xfe",
    ],
)
def test_refuses_content_that_cannot_be_reliably_classified(content):
    with pytest.raises(OnboardingInputError):
        classify_onboarding_input("upload.json", content=content)


def test_contract_assessment_separates_safe_generation_from_write_approval():
    assessment = assess_onboarding_input("openapi.yaml")

    assert assessment.status == "ready_to_validate"
    assert "read-only checks" in assessment.what_vqa_can_do[1]
    assert "explicit approval" in assessment.coverage_gaps[1]
