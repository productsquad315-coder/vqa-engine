# Contributing

## Dev setup

```bash
cd vqa-engine
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[test]"
playwright install
```

## Running the test suite

```bash
cd vqa-engine
pytest tests/unit          # fast, no browser, no network
pytest tests/integration   # spins up an in-process fake API + real browser
```

`tests/integration` needs Playwright's browsers installed (`playwright
install`) and has no external network dependency — the target API/UI it
tests against is started in-process by the test fixtures.

To also exercise `qa draft` (the one command that calls a model):

```bash
pip install -e ".[draft]"
```

## Before opening a PR

- `pytest` passes locally (`tests/unit` at minimum).
- New generation rules, CLI flags, or config fields are documented in
  `vqa-engine/docs/QA_ENGINEER_GUIDE.md` and/or the relevant README table.
- Dependencies stay exact-pinned in `pyproject.toml` — the determinism
  guarantee (same input, same test list, every run) depends on it.
- No secret, token, or real credential in a commit, test fixture, or demo
  config — use `${secret:NAME}` / `${env:NAME}` tokens and the
  `.secrets.yaml` pattern described in the README.

## Reporting a security issue

Please do not open a public issue for a security vulnerability. Open a
[private security advisory](../../security/advisories/new) on this repo
instead.
