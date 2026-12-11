"""G7's pure comparison function: does tenant B's read of tenant A's
resource look indistinguishable from a genuine not-found response."""

from vqa.execution.transport import Response
from vqa.validation.cross_tenant_check import check_cross_tenant_isolation


def _response(status, body):
    return Response(status=status, headers={}, body=body, elapsed_ms=5.0)


def test_matching_status_and_shape_passes():
    reference = _response(404, {"error_code": "NOT_FOUND_WIDGET", "message": "no widget with id x"})
    actual = _response(404, {"error_code": "NOT_FOUND_WIDGET", "message": "no widget with id y"})
    assert check_cross_tenant_isolation(reference, actual).passed


def test_different_status_fails_and_names_both():
    reference = _response(404, {"error_code": "NOT_FOUND_WIDGET"})
    actual = _response(200, {"widget_id": "w_1", "status": "draft"})
    result = check_cross_tenant_isolation(reference, actual)
    assert not result.passed
    assert "404" in result.reason and "200" in result.reason


def test_same_status_different_body_shape_fails():
    reference = _response(404, {"error_code": "NOT_FOUND_WIDGET", "message": "..."})
    actual = _response(404, {"widget_id": "w_1"})  # same status, real-data-shaped body
    result = check_cross_tenant_isolation(reference, actual)
    assert not result.passed
    assert "shape" in result.reason


def test_no_response_captured_fails_cleanly():
    result = check_cross_tenant_isolation(None, _response(404, {}))
    assert not result.passed


def test_non_dict_bodies_do_not_crash():
    reference = _response(404, None)
    actual = _response(404, None)
    assert check_cross_tenant_isolation(reference, actual).passed
