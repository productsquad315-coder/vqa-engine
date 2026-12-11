"""The streaming results.json writers must reproduce the old whole-document
output byte for byte, stay crash-safe, and cost time linear in the rows."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from vqa import atomic_io
from vqa.results.model import (
    RowSpill, TestResult, append_results_json, merge_worker_results_json, result_row_text, write_results_json,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "helpers"))
import synthetic_results as synth  # noqa: E402


# -- the old algorithms, kept verbatim as the reference ------------------------

def _default(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return f"<not JSON-serializable: {type(value).__name__}: {value!r}>"


def _ref_dump(payload) -> bytes:
    return (json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=True, default=_default) + "\n").encode("utf-8")


def ref_write(results, secrets=None) -> bytes:
    payload = {"results": [r.to_json_dict() for r in results]}
    if secrets:
        from vqa.plan.lockfile import mask_secrets

        payload = mask_secrets(payload, secrets)
    return _ref_dump(payload)


def ref_append(existing: bytes | None, results) -> bytes:
    payload = json.loads(existing.decode("utf-8")) if existing is not None else {"results": []}
    payload.setdefault("results", []).extend(r.to_json_dict() for r in results)
    return _ref_dump(payload)


def ref_merge(worker_texts: list[str], journal_texts: list[str], plan_ids: list[str]) -> bytes:
    merged = {}
    for text in worker_texts:
        for result in json.loads(text)["results"]:
            merged[result["test_id"]] = result
    for text in journal_texts:
        for line in text.splitlines():
            try:
                result = json.loads(line)
            except ValueError:
                continue
            merged.setdefault(result["test_id"], result)
    ordered = [merged[t] for t in plan_ids if t in merged]
    known = set(plan_ids)
    ordered.extend(r for t, r in merged.items() if t not in known)
    return _ref_dump({"results": ordered})


# -- shapes ----------------------------------------------------------------------

def _result(i: int, **overrides) -> TestResult:
    row = synth.make_result(i, n=50)
    row.update(overrides)
    return TestResult(**row)


def _shapes() -> dict[str, list[TestResult]]:
    return {
        "empty": [],
        "one": [_result(0)],
        "synthetic": [_result(i) for i in range(40)],
        "unicode": [_result(1, error="café ガンマ \U0001f600   \ud800")],
        "huge": [_result(2, response={"status": 200, "body": "x" * 400_000 + "\n" * 50})],
        "nested": [_result(3, request={"body": {"a": [[{"b": [{}, [], None, 1.5, -0.0, 1e300]}]], "": {"": []}}})],
        "non_ascii_keys": [_result(4, metadata={"kéy": 1, "キー": {"é": 2}, "b": 3, "B": 4})],
        "control_chars": [_result(5, error="a\x00b\x07c\x1b[0m\r\n\t\x7f\u0085")],
        "bytes_and_odd": [_result(6, response={"status": 200, "body": b"raw \xff bytes"}, evidence={"x": object})],
        "newline_keys": [_result(7, metadata={"a\nb": "c\nd", "plain": "\\n"})],
    }


@pytest.fixture(params=sorted(_shapes()))
def shape(request):
    return request.param, _shapes()[request.param]


def test_write_is_byte_identical_to_the_old_algorithm(tmp_path, shape):
    _name, results = shape
    path = tmp_path / "results.json"
    write_results_json(results, path)
    assert path.read_bytes() == ref_write(results)


def test_write_with_secret_masking_is_byte_identical(tmp_path):
    secrets = {"hunter2-value": "${secret:TOKEN}", "kéy": "${secret:K}"}
    results = [_result(0, error="token hunter2-value leaked", metadata={"hunter2-value": "kéy"}), _result(1)]
    path = tmp_path / "results.json"
    write_results_json(results, path, secrets)
    assert path.read_bytes() == ref_write(results, secrets)
    assert b"hunter2" not in path.read_bytes()


def test_a_secret_inside_the_results_key_still_matches_the_old_output(tmp_path):
    secrets = {"sult": "${secret:X}"}
    results = [_result(0)]
    path = tmp_path / "results.json"
    write_results_json(results, path, secrets)
    assert path.read_bytes() == ref_write(results, secrets)


def test_write_accepts_a_generator(tmp_path):
    path = tmp_path / "results.json"
    write_results_json((_result(i) for i in range(3)), path)
    assert path.read_bytes() == ref_write([_result(i) for i in range(3)])


def test_append_is_byte_identical_for_every_starting_shape(tmp_path, shape):
    name, existing = shape
    path = tmp_path / "results.json"
    base = ref_write(existing)
    path.write_bytes(base)
    extra = [_result(90), _result(91, error="ü\x1b")]
    append_results_json(extra, path)
    assert path.read_bytes() == ref_append(base, extra)
    # and the reference-written file still parses as the combined list
    assert len(json.loads(path.read_text(encoding="utf-8"))["results"]) == len(existing) + 2


def test_append_to_a_missing_file_and_with_no_rows(tmp_path):
    path = tmp_path / "results.json"
    append_results_json([_result(0)], path)
    assert path.read_bytes() == ref_append(None, [_result(0)])
    before = path.read_bytes()
    append_results_json([], path)
    assert path.read_bytes() == before == ref_append(before, [])
    other = tmp_path / "new.json"
    append_results_json([], other)
    assert other.read_bytes() == ref_append(None, [])


def test_repeated_appends_match_one_rewrite(tmp_path):
    path = tmp_path / "results.json"
    rows = [_result(i) for i in range(12)]
    write_results_json(rows[:5], path)
    for row in rows[5:]:
        append_results_json([row], path)
    assert path.read_bytes() == ref_write(rows)


def test_append_to_a_non_canonical_file_keeps_extra_keys_like_before(tmp_path):
    path = tmp_path / "results.json"
    original = json.dumps({"results": [_result(0).to_json_dict()], "meta": {"z": 1}}).encode()  # compact, extra key
    path.write_bytes(original)
    append_results_json([_result(1)], path)
    assert path.read_bytes() == ref_append(original, [_result(1)])
    assert json.loads(path.read_bytes())["meta"] == {"z": 1}


def test_a_failed_append_leaves_the_previous_file_and_no_temp_file(tmp_path, monkeypatch):
    path = tmp_path / "results.json"
    write_results_json([_result(i) for i in range(3)], path)
    before = path.read_bytes()

    def boom(src, dst):
        raise OSError("disk exploded")

    monkeypatch.setattr(atomic_io, "_replace_with_retry", boom)
    with pytest.raises(atomic_io.AtomicWriteError):
        append_results_json([_result(7)], path)
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["results.json"]


def test_an_unserializable_row_mid_stream_leaves_the_previous_file(tmp_path):
    path = tmp_path / "results.json"
    write_results_json([_result(0)], path)
    before = path.read_bytes()

    class Boom(TestResult):
        def to_json_dict(self):
            raise RuntimeError("bad row")

    with pytest.raises(RuntimeError):
        write_results_json([_result(1), Boom(**synth.make_result(2, n=50))], path)
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["results.json"]


def test_atomic_writer_cleans_up_and_keeps_the_old_file(tmp_path):
    target = tmp_path / "out.bin"
    target.write_bytes(b"old")
    with pytest.raises(KeyboardInterrupt):
        with atomic_io.atomic_writer(target) as handle:
            handle.write(b"partial")
            raise KeyboardInterrupt
    assert target.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["out.bin"]
    with atomic_io.atomic_writer(target) as handle:
        handle.write(b"new")
    assert target.read_bytes() == b"new"


def test_row_spill_keeps_first_position_and_last_value():
    spill = RowSpill()
    try:
        spill.put("a", "one")
        spill.put("b", "two")
        spill.put("a", "three")
        assert list(spill.keys()) == ["a", "b"]
        assert spill.get("a") == b"three" and spill.get("b") == b"two"
        spill.discard("b")
        assert "b" not in spill and len(spill) == 1
    finally:
        spill.close()


# -- merging worker files ---------------------------------------------------------

def _merge_case(tmp_path, with_plan_gaps: bool):
    rows = [synth.make_result(i, n=60) for i in range(30)]
    plan_ids = [r["test_id"] for r in rows]
    folder = tmp_path / ("gaps" if with_plan_gaps else "full")
    folder.mkdir()
    worker_texts = []
    for w in range(3):
        mine = rows[w::3]
        if w == 1:
            mine = mine + [{**rows[0], "status": "Fail"}]  # later file wins over an earlier duplicate
        text = json.dumps({"results": mine}, sort_keys=True, indent=2) + "\n"
        (folder / f"results.worker-gw{w}.json").write_text(text, encoding="utf-8")
        worker_texts.append(text)
    extra = {**rows[1], "test_id": "not-in-the-plan"}
    journal = "\n".join(
        [json.dumps(rows[29], sort_keys=True), json.dumps(extra, sort_keys=True), '{"test_id": "cut', ""]
    )
    (folder / "results.worker-gw9.journal.jsonl").write_text(journal, encoding="utf-8")
    shown_plan = plan_ids[2:] if with_plan_gaps else plan_ids
    (folder / "plan.json").write_text(json.dumps({"tests": [{"test_id": t} for t in shown_plan]}), encoding="utf-8")
    return folder, ref_merge(worker_texts, [journal], shown_plan)


@pytest.mark.parametrize("with_plan_gaps", [False, True])
def test_merge_is_byte_identical_to_the_old_algorithm(tmp_path, with_plan_gaps):
    folder, expected = _merge_case(tmp_path, with_plan_gaps)
    merge_worker_results_json(folder / "results.json", folder / "plan.json")
    assert (folder / "results.json").read_bytes() == expected
    assert sorted(p.name for p in folder.iterdir()) == ["plan.json", "results.json"]


def test_merge_with_only_a_journal_recovers_its_rows(tmp_path):
    rows = [synth.make_result(i, n=10) for i in range(3)]
    (tmp_path / "plan.json").write_text(json.dumps({"tests": [{"test_id": r["test_id"]} for r in rows]}))
    journal = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
    (tmp_path / "results.journal.jsonl").write_text(journal)
    merge_worker_results_json(tmp_path / "results.json", tmp_path / "plan.json")
    assert (tmp_path / "results.json").read_bytes() == ref_merge([], [journal], [r["test_id"] for r in rows])


# -- scale (ratio bounds: a quadratic path would be ~16x for 4x rows) ------------------

RATIO_LIMIT = 9.0


def _cpu(fn) -> float:
    best = float("inf")
    for _ in range(2):
        start = time.process_time()
        fn()
        best = min(best, time.process_time() - start)
    return max(best, 0.02)


def _light(n):
    return [TestResult(f"t{i:06d}", "o", "G1", "Pass", 200, 200, 1.0, {"m": "GET"}, None, None) for i in range(n)]


def test_write_scales_linearly(tmp_path):
    small, large = _light(1500), _light(6000)
    ratio = _cpu(lambda: write_results_json(large, tmp_path / "l.json")) / _cpu(
        lambda: write_results_json(small, tmp_path / "s.json")
    )
    assert ratio < RATIO_LIMIT, ratio


def test_appending_a_few_rows_does_not_cost_the_whole_file(tmp_path):
    """A single-row append to a big file stays flat; the old parse-and-rewrite grew with the file."""
    small_path, large_path = tmp_path / "s.json", tmp_path / "l.json"
    write_results_json(_light(1500), small_path)
    write_results_json(_light(12000), large_path)
    one = _light(1)
    small = _cpu(lambda: append_results_json(one, small_path))
    large = _cpu(lambda: append_results_json(one, large_path))
    assert large / small < 8.0, (small, large)  # 8x the rows; a reparse would be ~8x or more, a byte copy far less
    assert large < 1.0


def test_row_text_matches_the_nested_document_layout():
    row = _result(3).to_json_dict()
    doc = json.dumps({"results": [row, row]}, sort_keys=True, indent=2)
    assert doc.count(result_row_text(row)) == 2


# -- plugin retention -----------------------------------------------------------------

def test_spilled_results_write_the_same_bytes_as_holding_them(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from vqa.pytest_plugin import plugin
    from vqa.results.model import write_row_texts

    secrets = {"hunter2-value": "${secret:TOKEN}"}
    results = [_result(i, error="token hunter2-value leaked \u00e9") for i in range(6)]
    results[2] = _result(2, response={"status": 200, "body": b"\xff"})
    plan_order = [r.test_id for r in results][::-1] + ["never-ran"]

    ctx = SimpleNamespace(
        results={}, result_spill=RowSpill(), plan_order=plan_order, project=SimpleNamespace(secret_values=secrets),
    )
    try:
        for result in results[:4]:
            ctx.results[result.test_id] = result
            plugin._retain(ctx, result.test_id)
        assert all(ctx.results[r.test_id] is plugin._SPILLED for r in results[:4])
        # a re-run of an id replaces the earlier row; a failing render keeps the object instead
        ctx.results[results[0].test_id] = results[0]
        plugin._retain(ctx, results[0].test_id)
        bad = _result(5, request={"k": 1})
        bad.to_json_dict = lambda: (_ for _ in ()).throw(RuntimeError("no"))
        ctx.results[bad.test_id] = bad
        plugin._retain(ctx, bad.test_id)
        assert ctx.results[bad.test_id] is bad
        ctx.results[bad.test_id] = results[5]  # swap in a renderable one for the end-of-session write
        ctx.results[results[4].test_id] = results[4]
        target = tmp_path / "results.json"
        write_row_texts(target, plugin._ordered_row_texts(ctx))
    finally:
        ctx.result_spill.close()
    expected = [r for r in reversed(results)]
    assert target.read_bytes() == ref_write(expected, secrets)
