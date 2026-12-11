"""A crash inside the engine must leave a recorded result, never a hole."""

from types import SimpleNamespace

import pytest

from vqa.pytest_plugin import plugin


def _ctx():
    return SimpleNamespace(
        plan_tests={"op.happy": {
            "test_id": "op.happy", "operation_id": "op", "rule": "G1", "expected_status": 200,
            "request": {"headers": {"Authorization": "Bearer secret"}, "body": None},
            "metadata": {"endpoint": "GET /op"},
        }},
        project=SimpleNamespace(
            contract=None, resources=None,
            qa_config=SimpleNamespace(sensitive_fields=["Authorization"], latency_thresholds_ms={}, error_envelope_schema=None),
        ),
        env_config=SimpleNamespace(headers={}, secondary_tenant_headers={}),
        qa_data=None, transport=None, run_id="run", ui_runtime=None, results={},
    )


def test_an_unexpected_crash_is_recorded_as_an_engine_error_and_still_fails(monkeypatch):
    def boom(*args, **kwargs):
        raise AttributeError("'str' object has no attribute 'items'")

    monkeypatch.setattr(plugin, "run_test", boom)
    ctx = _ctx()

    with pytest.raises(AttributeError):
        plugin.run_one("op.happy", ctx)

    recorded = ctx.results["op.happy"]
    assert recorded.status == "EngineError"
    assert recorded.cause == "engine"
    assert "AttributeError" in recorded.error
    assert recorded.expected_status == 200
    assert "secret" not in str(recorded.request)


def test_every_finished_result_is_journaled_with_secrets_masked(monkeypatch, tmp_path):
    import json

    from vqa.results import TestResult

    def fake_run_test(test_def, *args, **kwargs):
        return TestResult("op.happy", "op", "G1", "Pass", 200, 200, 1.0, {}, None, "token hunter2-value leaked", {})

    monkeypatch.setattr(plugin, "run_test", fake_run_test)
    ctx = _ctx()
    ctx.journal_path = tmp_path / "results.journal.jsonl"
    ctx.project.secret_values = {"hunter2-value": "${secret:TOKEN}"}

    plugin.run_one("op.happy", ctx)

    lines = ctx.journal_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["test_id"] == "op.happy"
    assert "hunter2-value" not in lines[0]
