"""The single collectable test function -- one invocation per plan entry.

Deliberately contains NO hook implementations (no `pytest_addoption`,
`pytest_generate_tests`, etc). Those live in plugin.py, which is registered
as a plugin object; this file is what's passed to pytest as a collection
target. Both in one file would make `pytest_generate_tests` fire twice
(once as a registered plugin hook, once because pytest treats a collected
test module as an implicit hook holder too) -- verified this raises
"duplicate parametrization" if not split this way.
"""

from __future__ import annotations

from .plugin import run_one


def test_plan_entry(plan_test_id: str, qa_session_context) -> None:
    run_one(plan_test_id, qa_session_context)
