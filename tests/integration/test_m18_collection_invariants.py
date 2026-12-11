import json
from pathlib import Path
import yaml
from vqa.orchestrate import qa_run

SAMPLE_PROJECT = Path(__file__).parent.parent / "fixtures" / "sample_project"
SAMPLE_SPEC = Path(__file__).parent.parent / "fixtures" / "sample_api" / "openapi.json"


def test_collection_filter_sort_and_repeat_stability_over_http(tmp_path, live_server, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", "test-secret-value")
    project = tmp_path / "project"; project.mkdir()
    spec = json.loads(SAMPLE_SPEC.read_text(encoding="utf-8"))
    spec["paths"]["/catalog"] = {"get":{"operationId":"listCatalog","parameters":[{"name":"status","in":"query","schema":{"type":"string"}},{"name":"sort","in":"query","schema":{"type":"string"}}],"responses":{"200":{"description":"ok"}}}}
    spec_path=tmp_path/"openapi.json"; spec_path.write_text(json.dumps(spec),encoding="utf-8")
    qa=yaml.safe_load((SAMPLE_PROJECT/"qa.yaml").read_text(encoding="utf-8")); qa["spec"]=str(spec_path); qa["environments"]["local"]["url"]=live_server.base_url
    qa["collection_invariants"]=[{"operation":"listCatalog","query":{"status":"active","sort":"rank"},"items_path":"$.items","item_id_path":"$.id","filter_field_path":"$.status","filter_value":"active","sort_field_path":"$.rank","sort_direction":"asc"}]
    (project/"qa.yaml").write_text(yaml.safe_dump(qa),encoding="utf-8")
    qa_run(project,environment="local",pytest_args=["-k","collection_invariants"])
    result=next(r for r in json.loads((project/"results.json").read_text())["results"] if r["rule"]=="G18")
    assert result["status"]=="Pass",result["error"]
