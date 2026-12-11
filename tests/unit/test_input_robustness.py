"""Hostile / malformed / oversized input must work or fail with one clear
sentence naming the file -- never a traceback, hang or memory blow-up.

The corpus is generated deterministically by tests/helpers/input_corpus.py
(seeded, local only). Cases that could hang or exhaust memory in a regression
run in a subprocess with a 20-60s timeout and a memory cap
(tests/helpers/input_probe.py); the cheap ones run in-process.
"""
from __future__ import annotations

import http.server
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "helpers"))

from input_corpus import base_spec, mutate, spec_corpus, yaml_bomb  # noqa: E402
from input_probe import run_probe  # noqa: E402

from vqa.config.errors import ConfigValidationError  # noqa: E402
from vqa.config.loader import load_qa_project  # noqa: E402
from vqa.contract import SpecLoadError, load_contract  # noqa: E402
from vqa.safe_input import CONFIG_LIMITS, SPEC_LIMITS, Limits, SafeInputError, parse_document  # noqa: E402
from vqa.safe_names import safe_filename, unsafe_name_reason  # noqa: E402

CORPUS = spec_corpus()

# Cases that must be refused (value: a fragment the single-sentence reason must contain).
REFUSED = {
    "empty": "empty",
    "null": "empty",
    "top_list": "list",
    "top_string": "str",
    "top_number": "int",
    "truncated_json": "not valid YAML",
    "truncated_yaml": "not valid YAML",
    "latin1_bytes": "UTF-8",
    "binary_garbage": "UTF-8",
    "nul_bytes": "not valid YAML",
    "duplicate_keys": "duplicate key 'openapi'",
    "yaml_bomb": "expands to more than",
    "yaml_self_alias": "circular",
    "yaml_python_tag": "not valid YAML",
    "deep_array_1500": "levels deep",
    "deep_object_1500": "levels deep",
    "deep_allof_3000": "levels deep",
    "paths_is_list": "paths",
    "operation_is_string": "paths",
    "ref_missing": "cannot be resolved",
    "ref_external_http": "http references are never fetched",
    "ref_external_file": "must stay inside",
    "ref_external_relative": "must stay inside",
    "path_unmatched_braces": "unmatched or empty brace",
    "duplicate_operation_ids": "not unique",
    "opid_slash": "path separator",
    "opid_backslash": "path separator",
    "opid_control": "control",
    "opid_trailing_dot": "dot",
    "opid_unicode": "control or bidirectional",
    "opid_huge": "longer than",
    "opid_case_collide": "letter case",
    "opid_number": "operationId",
    "weird_servers": "servers",
    "negative_lengths": "not valid under any",
    "allof_cycle": "too deeply",
}
# Cases that load fine (hostile-looking but legal).
ACCEPTED = [
    "bom_json", "utf16_json", "huge_maxlength", "huge_array_bounds", "huge_int_bounds", "min_greater_than_max",
    "unknown_format", "oneof_500", "self_ref", "ref_siblings", "type_array_31", "pattern_catastrophic",
    "pattern_invalid", "opid_windows_reserved",
]
SUBPROCESS_ONLY = {"yaml_bomb", "deep_array_1500", "deep_object_1500", "deep_allof_3000", "allof_cycle", "ops_5000"}
# Spec loads but the plan phase used to allocate gigabytes / loop for minutes.
PLAN_HAZARDS = ["huge_enum_300k", "huge_maxlength", "huge_array_bounds", "type_array_31", "min_greater_than_max", "pattern_invalid"]


def _write_spec(tmp_path: Path, name: str) -> Path:
    path = tmp_path / "spec.yaml"
    path.write_bytes(CORPUS[name])
    return path


def _assert_one_sentence(message: str, path: Path) -> None:
    assert path.name in message or "Spec" in message, message
    assert len(message) < 700, f"message too long ({len(message)}): {message[:200]}"
    assert "Traceback" not in message


@pytest.mark.parametrize("name", sorted(set(REFUSED) - SUBPROCESS_ONLY))
def test_hostile_spec_is_refused_with_one_clear_sentence(tmp_path, name):
    path = _write_spec(tmp_path, name)
    with pytest.raises(SpecLoadError) as exc_info:
        load_contract(path)
    message = str(exc_info.value)
    assert REFUSED[name] in message, message
    _assert_one_sentence(message, path)


@pytest.mark.parametrize("name", ACCEPTED)
def test_legal_but_odd_spec_still_loads(tmp_path, name):
    if name in ("huge_maxlength", "huge_array_bounds"):
        pytest.skip("covered by the plan-phase subprocess test")
    assert load_contract(_write_spec(tmp_path, name)).operations


@pytest.mark.parametrize("name", sorted(SUBPROCESS_ONLY & set(REFUSED)))
def test_resource_bomb_specs_are_refused_in_bounded_time_and_memory(tmp_path, name):
    result = run_probe("contract", _write_spec(tmp_path, name), timeout=40, max_mb=800)
    assert result["verdict"] == "spec_error", result
    assert REFUSED[name] in result["message"]
    assert result["seconds"] < 20


@pytest.mark.parametrize("name", PLAN_HAZARDS)
def test_plan_phase_never_allocates_what_the_schema_asks_for(tmp_path, name):
    project = tmp_path / "p"
    project.mkdir()
    (project / "spec.yaml").write_bytes(CORPUS[name])
    (project / "qa.yaml").write_text(
        "environments:\n  local:\n    url: http://127.0.0.1:1\nvalidation_error_status: 422\nspec: spec.yaml\n"
    )
    result = run_probe("project", project, timeout=60, max_mb=400)
    assert result["verdict"] in ("ok", "config_error"), result


def test_5000_operation_spec_plans_in_bounded_time_and_memory(tmp_path):
    project = tmp_path / "p"
    project.mkdir()
    (project / "spec.yaml").write_bytes(CORPUS["ops_5000"])
    (project / "qa.yaml").write_text(
        "environments:\n  local:\n    url: http://127.0.0.1:1\nvalidation_error_status: 422\nspec: spec.yaml\n"
    )
    result = run_probe("project", project, timeout=120, max_mb=600)
    assert result["verdict"] == "ok" and result["tests"] == 5000, result


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_seeded_mutations_of_a_valid_spec_never_escape_as_a_traceback(tmp_path, seed):
    bad = []
    for name, data in mutate(json.dumps(base_spec()).encode(), seed, count=25).items():
        path = tmp_path / f"{name}.json"
        path.write_bytes(data)
        try:
            load_contract(path)
        except SpecLoadError as exc:
            if len(str(exc)) > 700 or "\n\n" in str(exc):
                bad.append((name, str(exc)[:200]))
        except Exception as exc:  # noqa: BLE001
            bad.append((name, f"{type(exc).__name__}: {str(exc)[:120]}"))
    assert not bad, f"seed {seed}: {bad}"


# -- external references are never fetched ------------------------------------


@pytest.fixture
def counting_server():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            body = b'{"Evil": {"type": "string"}}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", hits
    server.shutdown()


def test_http_refs_are_never_fetched(tmp_path, counting_server):
    url, hits = counting_server
    corpus = spec_corpus(external_url=url)
    path = tmp_path / "spec.json"
    path.write_bytes(corpus["ref_external_http"])
    with pytest.raises(SpecLoadError, match="never fetched"):
        load_contract(path)
    assert hits == []


def test_nested_http_ref_inside_an_allowed_file_is_not_fetched_either(tmp_path, counting_server):
    url, hits = counting_server
    (tmp_path / "defs.json").write_text(json.dumps({"X": {"$ref": f"{url}/schema.json#/Evil"}}))
    spec = base_spec()
    spec["paths"]["/things/{thing_id}"]["put"]["requestBody"]["content"]["application/json"]["schema"] = {"$ref": "defs.json#/X"}
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    with pytest.raises(SpecLoadError):
        load_contract(tmp_path / "spec.json")
    assert hits == []


def test_sibling_file_refs_still_work_but_cannot_leave_the_spec_folder(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "defs.json").write_text(json.dumps({"X": {"type": "object", "required": ["z"], "properties": {"z": {"type": "string"}}}}))
    spec = base_spec()
    spec["paths"]["/things/{thing_id}"]["put"]["requestBody"]["content"]["application/json"]["schema"] = {"$ref": "sub/defs.json#/X"}
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    assert load_contract(tmp_path / "spec.json").get("putThing").request_body_schema["required"] == ["z"]

    (tmp_path / "secret.json").write_text(json.dumps({"X": {"enum": ["TOP-SECRET"]}}))
    (tmp_path / "sub" / "spec.json").write_text(json.dumps(spec).replace("sub/defs.json", "../secret.json"))
    with pytest.raises(SpecLoadError, match="must stay inside"):
        load_contract(tmp_path / "sub" / "spec.json")


# -- safe_input rules -----------------------------------------------------------


def test_yaml_12_scalars_are_text_not_booleans_or_octal():
    data = parse_document("a: [yes, no, on, off, y, n, 12:30, 2024-01-02, 1e3, 0o17, true]", "f", SPEC_LIMITS)
    assert data["a"] == ["yes", "no", "on", "off", "y", "n", "12:30", "2024-01-02", 1000.0, 15, True]


def test_leading_zero_numbers_are_refused_in_config_with_a_fix():
    with pytest.raises(SafeInputError, match="leading zeros.*'01234'"):
        parse_document("zip: 01234", "cases/a.yaml", CONFIG_LIMITS, reject_leading_zero_numbers=True)
    assert parse_document("zip: '01234'", "f", CONFIG_LIMITS, reject_leading_zero_numbers=True) == {"zip": "01234"}


def test_duplicate_keys_name_both_lines():
    with pytest.raises(SafeInputError, match=r"line 3: duplicate key 'a' \(first defined on line 1\)"):
        parse_document("a: 1\nb: 2\na: 3\n", "qa.yaml")


def test_numeric_and_string_keys_that_collide_after_json_are_duplicates():
    with pytest.raises(SafeInputError, match="duplicate key"):
        parse_document("200: a\n'200': b\n", "f", json_normalize=True)


def test_alias_expansion_is_bounded_and_fast():
    with pytest.raises(SafeInputError, match="expands to more than"):
        parse_document(yaml_bomb(levels=12).decode(), "f", Limits(max_bytes=10**7, max_depth=100, max_nodes=100_000))


def test_oversized_file_is_refused_before_reading(tmp_path):
    path = tmp_path / "big.yaml"
    path.write_bytes(b"a: 1\n" * 10)
    from vqa.safe_input import load_document

    with pytest.raises(SafeInputError, match="over the 0 MiB limit"):
        load_document(path, Limits(max_bytes=10, max_depth=10, max_nodes=10))


# -- config files ---------------------------------------------------------------


def _project(tmp_path: Path, qa_extra: str = "", spec: str = "spec.json") -> Path:
    (tmp_path / "spec.json").write_text(json.dumps(base_spec()))
    (tmp_path / "qa.yaml").write_text(
        "environments:\n  local:\n    url: http://127.0.0.1:1\nvalidation_error_status: 422\n" + f"spec: {spec}\n" + qa_extra
    )
    return tmp_path


def _errors(project: Path) -> list[str]:
    with pytest.raises(ConfigValidationError) as exc_info:
        load_qa_project(project)
    return [str(e) for e in exc_info.value.errors]


def test_spec_pointing_at_a_folder_is_a_sentence(tmp_path):
    (tmp_path / "specs").mkdir()
    errors = _errors(_project(tmp_path, spec="specs"))
    assert any("is a folder" in e for e in errors), errors


def test_qa_yaml_that_is_a_folder_or_a_list_or_duplicated_is_a_sentence(tmp_path):
    project = tmp_path / "p"
    project.mkdir()
    (project / "qa.yaml").mkdir()
    assert any("qa.yaml" in e for e in _errors(project))
    (project / "qa.yaml").rmdir()
    (project / "qa.yaml").write_text("- a\n- b\n")
    assert _errors(project)
    (project / "qa.yaml").write_text("spec: a\nspec: b\n")
    assert any("duplicate key 'spec'" in e for e in _errors(project))


def test_utf16_config_file_written_by_powershell_is_read(tmp_path):
    project = _project(tmp_path)
    text = (project / "qa.yaml").read_text()
    (project / "qa.yaml").write_bytes(text.encode("utf-16"))
    assert load_qa_project(project).qa_config.spec == "spec.json"


def test_alias_bomb_in_a_case_file_is_a_sentence(tmp_path):
    project = _project(tmp_path)
    (project / "cases").mkdir()
    bomb = yaml_bomb(levels=12).decode().split("x-bomb:")[1]
    (project / "cases" / "a.yaml").write_text("- name: x\n  operation: getThing\n  extra:\n" + bomb)
    errors = _errors(project)
    assert any("expands to more than" in e and "cases/a.yaml" in e for e in errors), errors


def test_10k_case_file_loads_in_bounded_time(tmp_path):
    import time

    project = _project(tmp_path)
    (project / "cases").mkdir()
    lines = []
    for i in range(10_000):
        lines += [f"- name: case {i}", "  operation: getThing", "  path: {thing_id: abc}", "  expect: {status: 200}"]
    (project / "cases" / "many.yaml").write_text("\n".join(lines) + "\n")
    started = time.perf_counter()
    loaded = load_qa_project(project)
    assert sum(len(v) for v in loaded.cases.by_file.values()) == 10_000
    assert time.perf_counter() - started < 60


@pytest.mark.parametrize("name", ["../evil", "a/b", "CON", "bad.", " lead", "nul\x00", "x" * 80])
def test_unsafe_environment_names_are_refused(tmp_path, name):
    project = _project(tmp_path)
    (project / "qa.yaml").write_text(
        "environments:\n  " + json.dumps(name) + ":\n    url: http://127.0.0.1:1\nvalidation_error_status: 422\nspec: spec.json\n"
    )
    assert any("environment name" in e for e in _errors(project))


@pytest.mark.parametrize("name", ["staging eu", "café", "prod-2"])
def test_spaces_and_unicode_in_environment_names_work(tmp_path, name):
    project = _project(tmp_path)
    (project / "qa.yaml").write_text(
        "environments:\n  " + json.dumps(name, ensure_ascii=False) + ":\n    url: http://127.0.0.1:1\nvalidation_error_status: 422\nspec: spec.json\n",
        encoding="utf-8",
    )
    assert name in load_qa_project(project).qa_config.environments


def test_norway_problem_in_a_case_body_keeps_the_text(tmp_path):
    project = _project(tmp_path)
    (project / "cases").mkdir()
    (project / "cases" / "a.yaml").write_text(
        "- name: country\n  operation: putThing\n  path: {thing_id: abc}\n  body: {name: x, country: NO, flag: yes}\n  expect: {status: 200}\n"
    )
    body = load_qa_project(project).cases.by_file["a.yaml"][0].body
    assert body["country"] == "NO" and body["flag"] == "yes"


# -- file-name safety -----------------------------------------------------------


@pytest.mark.parametrize("name", ["a/b", "a" + chr(92) + "b", "CON", "nul.txt", "x.", "x ", "", "..", "a:b", "a\x00b", "a‮b"])
def test_unsafe_names_are_flagged(name):
    assert unsafe_name_reason(name)


@pytest.mark.parametrize("name", ["staging eu", "café", "prod-2", "v1.2"])
def test_ordinary_names_are_allowed(name):
    assert unsafe_name_reason(name) is None


def test_safe_filename_never_collides_or_escapes():
    inputs = ["a/b", "a_b", "A/B", "a" + chr(92) + "b", "CON", "con", "nul.", "..", "../../x", "x" * 300, "x" * 301, "café", "cafe", "", " "]
    outputs = [safe_filename(value) for value in inputs]
    assert len({o.lower() for o in outputs}) == len(set(inputs))
    for out in outputs:
        assert out and out == out.lower() and not out.endswith(".") and len(out) <= 80
        assert set(out) <= set("abcdefghijklmnopqrstuvwxyz0123456789._-")
        assert out.split(".")[0] not in ("con", "nul", "aux", "prn")
