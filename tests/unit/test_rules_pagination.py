from vqa.config import PaginationDef
from vqa.rules.pagination import generate


def test_generates_a_check_for_each_declared_collection():
    result = generate([PaginationDef(operation="listWidgets", page_parameter="page")])

    assert result.tests[0].test_id == "listWidgets.pagination"
    assert result.tests[0].rule == "G15"
    assert result.tests[0].metadata["kind"] == "pagination"


def test_two_definitions_for_one_operation_keep_ids_unique():
    from vqa.config import PaginationDef
    from vqa.rules import async_jobs, collection_invariants, rate_limits  # noqa: F401
    from vqa.rules.pagination import generate

    defs = [PaginationDef(operation="listWidgets", page_parameter="page"),
            PaginationDef(operation="listWidgets", page_parameter="p")]
    assert [t.test_id for t in generate(defs).tests] == ["listWidgets.pagination", "listWidgets.pagination.2"]
