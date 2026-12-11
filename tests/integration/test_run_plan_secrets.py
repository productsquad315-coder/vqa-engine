"""A credential a declared case pulls in must reach the API but never the run folder."""

import http.server
import json
import threading

import yaml

from vqa.orchestrate import qa_run


class _EchoHeaderHandler(http.server.BaseHTTPRequestHandler):
    seen: list[str] = []

    def do_GET(self):
        type(self).seen.append(self.headers.get("X-Case-Token", ""))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *args):
        pass


def test_case_secret_is_sent_to_the_api_but_not_written_to_the_run_plan(tmp_path, monkeypatch):
    secret = "s3cr3t-case-token-value"
    monkeypatch.setenv("CASE_TOKEN", secret)
    _EchoHeaderHandler.seen = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _EchoHeaderHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        (tmp_path / "openapi.json").write_text(json.dumps({
            "openapi": "3.0.3", "info": {"title": "echo", "version": "1"},
            "paths": {"/echo": {"get": {
                "operationId": "echo",
                "responses": {"200": {"description": "ok", "content": {"application/json": {"schema": {
                    "type": "object", "properties": {"ok": {"type": "boolean"}},
                }}}}},
            }}},
        }), encoding="utf-8")
        (tmp_path / "qa.yaml").write_text(yaml.safe_dump({
            "spec": "openapi.json",
            "environments": {"local": {"url": f"http://127.0.0.1:{server.server_address[1]}"}},
            "coverage_exceptions": [], "validation_error_status": 400,
        }), encoding="utf-8")
        (tmp_path / "cases").mkdir()
        (tmp_path / "cases" / "token.yaml").write_text(yaml.safe_dump([{
            "name": "token is accepted", "operation": "echo",
            "headers": {"X-Case-Token": "${secret:CASE_TOKEN}"},
            "expect": {"status": 200}, "source": "integration fixture",
        }]), encoding="utf-8")

        _, plan_path, results_path = qa_run(
            tmp_path, environment="local", plan_out=tmp_path / "run" / "plan.json",
            results_out=tmp_path / "run" / "results.json", pytest_args=["-k", "token_is_accepted"],
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)

    assert _EchoHeaderHandler.seen == [secret]
    assert secret not in plan_path.read_text(encoding="utf-8")
    assert "${secret:CASE_TOKEN}" in plan_path.read_text(encoding="utf-8")
    assert secret not in results_path.read_text(encoding="utf-8")
    [result] = json.loads(results_path.read_text(encoding="utf-8"))["results"]
    assert result["status"] == "Pass"
