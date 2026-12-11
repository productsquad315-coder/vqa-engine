"""Swagger 2.0 conversion must result in the intended real wire request."""

import http.server
import json
import threading

import yaml

from vqa.orchestrate import qa_run
from vqa.contract.swagger2 import convert_swagger2_to_openapi3


class _SwaggerFormHandler(http.server.BaseHTTPRequestHandler):
    requests: list[tuple[str, bytes]] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        type(self).requests.append((self.headers.get("Content-Type", ""), body))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"accepted": true}')

    def log_message(self, *args):
        pass


def test_swagger2_formdata_executes_as_urlencoded_form(tmp_path):
    _SwaggerFormHandler.requests = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _SwaggerFormHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        spec = {
            "swagger": "2.0",
            "info": {"title": "Legacy form API", "version": "1"},
            "consumes": ["application/x-www-form-urlencoded"],
            "produces": ["application/json"],
            "paths": {"/submit": {"post": {
                "operationId": "submitForm",
                "parameters": [
                    {"name": "name", "in": "formData", "required": True, "type": "string", "default": "Ada Lovelace"},
                    {"name": "active", "in": "formData", "required": True, "type": "boolean", "default": True},
                ],
                "responses": {"200": {"description": "accepted", "schema": {
                    "type": "object", "properties": {"accepted": {"type": "boolean"}}, "required": ["accepted"]
                }}},
            }}},
        }
        (tmp_path / "swagger.json").write_text(json.dumps(spec), encoding="utf-8")
        converted_path = tmp_path / "swagger.openapi3.generated.json"
        converted_path.write_text(json.dumps(convert_swagger2_to_openapi3(spec)), encoding="utf-8")
        (tmp_path / "qa.yaml").write_text(yaml.safe_dump({
            "spec": converted_path.name,
            "environments": {"local": {"url": f"http://127.0.0.1:{server.server_address[1]}"}},
            "coverage_exceptions": [],
            "validation_error_status": 400,
        }), encoding="utf-8")
        cases_dir = tmp_path / "cases"
        cases_dir.mkdir()
        (cases_dir / "legacy-form.yaml").write_text(yaml.safe_dump([{
            "name": "legacy form submission",
            "source": "reviewed Swagger 2 integration fixture",
            "operation": "submitForm",
            "body": {"name": "Ada Lovelace", "active": True},
            "expect": {"status": 200, "body": {"accepted": True}},
        }]), encoding="utf-8")

        _, _, results_path = qa_run(tmp_path, environment="local", pytest_args=["-k", "legacy_form_submission"])
        results = json.loads(results_path.read_text(encoding="utf-8"))["results"]
    finally:
        server.shutdown()
        thread.join(timeout=5)

    [result] = results
    assert result["status"] == "Pass", result["error"]
    [(content_type, body)] = _SwaggerFormHandler.requests
    assert content_type.startswith("application/x-www-form-urlencoded")
    assert body in {b"name=Ada+Lovelace&active=true", b"active=true&name=Ada+Lovelace"}
