"""A write that consumes an already-owned fixture (e.g. a widget) but whose
own response ALSO returns a second, different id-shaped field nothing in
resources.yaml owns stays Blocked -- even with writes approved -- rather
than firing for real and creating an un-cleaned-up secondary resource.
"""

import json
from pathlib import Path

import yaml

from vqa.orchestrate import qa_run_full

SAMPLE_API_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def test_a_second_unowned_id_field_in_the_response_stays_blocked(widget_project, live_server):
    # Patch a local copy of the spec -- never the shared fixtures/sample_api
    # file other tests read concurrently.
    spec = json.loads(SAMPLE_API_SPEC.read_text(encoding="utf-8"))
    spec["components"]["schemas"]["Widget"]["properties"]["job_id"] = {"type": "string"}
    local_spec_path = widget_project / "openapi.json"
    local_spec_path.write_text(json.dumps(spec), encoding="utf-8")

    qa_yaml = yaml.safe_load((widget_project / "qa.yaml").read_text(encoding="utf-8"))
    qa_yaml["spec"] = str(local_spec_path.resolve())
    (widget_project / "qa.yaml").write_text(yaml.safe_dump(qa_yaml), encoding="utf-8")

    # read_only=False: writes are allowed project-wide; the unowned job_id
    # field must still block createWidget on its own, with no request sent.
    result = qa_run_full(widget_project, environment="local")

    payload = json.loads(result.results_path.read_text(encoding="utf-8"))
    # Scoped to the one generated G1 happy-path test this gate targets --
    # not every createWidget result: the project's own authored
    # `auth.missing_api_key_is_rejected` declared case also touches
    # createWidget, runs for real regardless (a human-reviewed case is this
    # gate's deliberate exception, same as the ownership gate it extends),
    # and separately fails for an unrelated, pre-existing reason (the
    # sample spec never declares a 401 response) -- not this gate's concern.
    create_results = [r for r in payload["results"] if r["test_id"] == "createWidget.happy"]

    assert create_results
    assert all(r["status"] == "Blocked" for r in create_results)
    assert all(r["evidence"]["request_sent"] is False for r in create_results)
    assert all("job_id" in (r["error"] or "") for r in create_results)
    assert all("second created resource" in (r["error"] or "") for r in create_results)
    assert all(r["metadata"].get("blocked_category") == "needs_decision" for r in create_results)
