"""A project-local secrets file, so a QA engineer sets credentials ONCE per
project instead of re-exporting environment variables in every new terminal.

File: `<project_dir>/.secrets.yaml` -- a flat mapping of NAME -> value, using
the exact same names referenced elsewhere as ${secret:NAME}/${env:NAME}:

    SCENDQR_API_KEY: the-real-key
    SCENDQR_ONBOARDING_KEY: the-real-onboarding-key

This file holds real credentials in plaintext on disk, so it is NEVER meant
to be committed -- see ensure_gitignored() below, which every project
scaffold (and `qa lint`) checks.

Precedence (locked, matches how env-var overrides normally work): an actual
OS environment variable, if set, always wins over this file -- so CI/CD or
a one-off override (`export NAME=...`) still works exactly as before. This
file is only ever the FALLBACK.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Optional

import yaml

LOCAL_SECRETS_FILENAME = ".secrets.yaml"


class LocalSecretsError(Exception):
    """`.secrets.yaml` exists but isn't shaped correctly."""


def load_local_secrets(project_dir: Path | str) -> dict[str, str]:
    path = Path(project_dir) / LOCAL_SECRETS_FILENAME
    if not path.is_file():
        return {}
    problem = exposure_problem(path)
    if problem:
        raise LocalSecretsError(f"{path}: {problem}")
    with path.open("r", encoding="utf-8") as fh:
        try:
            raw = yaml.safe_load(fh) or {}
        except yaml.YAMLError as exc:
            raise LocalSecretsError(f"{path}: not valid YAML: {exc}") from exc
        except UnicodeDecodeError as exc:
            raise LocalSecretsError(f"{path}: not valid UTF-8 text; re-save the file as UTF-8") from exc
    if not isinstance(raw, dict):
        raise LocalSecretsError(f"{path}: expected a flat mapping of NAME: value")
    for name, value in raw.items():
        if not isinstance(value, str):
            raise LocalSecretsError(
                f"{path}: {name!r} must be a plain string value, got {type(value).__name__}"
            )
    return raw


def is_gitignored(project_dir: Path | str) -> Optional[bool]:
    """Best-effort check: does this project's .gitignore cover the secrets
    file? Returns None if there's no .secrets.yaml to worry about, or no way
    to tell (git not available / not a repo) -- callers should treat None as
    "can't confirm, don't alarm".
    """
    project_dir = Path(project_dir)
    secrets_path = project_dir / LOCAL_SECRETS_FILENAME
    if not secrets_path.is_file():
        return None

    gitignore_path = project_dir / ".gitignore"
    if not gitignore_path.is_file():
        return False
    patterns = gitignore_path.read_text(encoding="utf-8").splitlines()
    for pattern in patterns:
        pattern = pattern.strip()
        if pattern in (LOCAL_SECRETS_FILENAME, f"/{LOCAL_SECRETS_FILENAME}", ".secrets.yaml", "*.secrets.yaml", ".secrets*"):
            return True
    return False


def _git(directory: Path, *args: str) -> Optional[int]:
    """Exit code of a git query, or None when git/the repository is unavailable."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(directory), *args], capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.returncode


def exposure_problem(path: Path) -> Optional[str]:
    """Why this secrets file must not be used, or None.

    Refused when git can see it: tracked files are already in history, and an
    untracked, un-ignored one is one `git add .` from being committed. Also
    refused when other local users can read it (POSIX; Windows ACLs are not
    inspected). Where git is not installed or the folder is not a repository,
    nothing can be said and the file is used."""
    directory = path.parent
    name = path.name
    if _git(directory, "ls-files", "--error-unmatch", "--", name) == 0:
        return (
            f"{name} is tracked by git, so its credentials are in the repository history. "
            f"Run `git rm --cached {name}`, add it to .gitignore, and rotate the credentials it holds."
        )
    if _git(directory, "check-ignore", "-q", "--", name) == 1:
        return (
            f"{name} is not gitignored, so `git add .` would commit your credentials. "
            f"Add the line {name} to .gitignore."
        )
    if os.name == "posix":
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            return None
        if mode & 0o077:
            return f"{name} is readable by other users (mode {mode:03o}). Run `chmod 600 {name}`."
    return None
