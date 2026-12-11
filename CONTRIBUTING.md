# Contributing

## Dev setup

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[test]"
```

## Running the test suite

```bash
pytest tests/unit          # fast, no network
pytest tests/integration   # spins up an in-process fake API; no external network dependency
```

To also exercise `qa draft-setup` (the one command that calls a model):

```bash
pip install -e ".[draft]"
```

## Before opening a PR

- `pytest` passes locally (`tests/unit` at minimum).
- New generation rules, CLI commands, or config fields are documented in
  the README's command table and/or `qa.yaml` schema docs.
- Dependencies stay exact-pinned in `pyproject.toml` — the determinism
  guarantee (same input, same test list, every run) depends on it.
- No secret, token, or real credential in a commit, test fixture, or demo
  config — use `${secret:NAME}` / `${env:NAME}` tokens and the
  `.secrets.yaml` pattern described in the README.

## Reporting a security issue

Please do not open a public issue for a security vulnerability. Open a
[private security advisory](../../security/advisories/new) on this repo
instead.
