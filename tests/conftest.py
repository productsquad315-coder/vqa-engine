"""Suite-wide fixtures."""

import os

import pytest


@pytest.fixture(autouse=True, scope="session")
def _tmp_dirs_are_not_inside_an_ambient_git_repo(tmp_path_factory):
    """`.secrets.yaml` is refused when git can see it untracked-and-unignored.
    A developer whose home folder (and so %TEMP%) sits inside some git repo
    must not make every temp project look like part of it. Tests that need a
    repository `git init` their own folder, which is still found."""
    previous = os.environ.get("GIT_CEILING_DIRECTORIES")
    os.environ["GIT_CEILING_DIRECTORIES"] = str(tmp_path_factory.getbasetemp())
    yield
    if previous is None:
        os.environ.pop("GIT_CEILING_DIRECTORIES", None)
    else:
        os.environ["GIT_CEILING_DIRECTORIES"] = previous
