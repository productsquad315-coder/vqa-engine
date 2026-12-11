# `qa draft` — AI-assisted authoring

Status: **implemented** (`qa draft`, `qa draft-promote`). This document is the scope and
design for the one deliberate exception to VQA's "no AI at run time" rule: a bounded,
human-gated command that turns a requirement plus whatever was handed over with it into a
*draft* declared UI case — something a person reviews once, and which runs with zero AI
involvement forever after.

## Usage

```bash
pip install "vqa-engine[draft]"     # anthropic, pypdf, python-docx -- not needed by any other command
export ANTHROPIC_API_KEY=sk-ant-...

qa draft "add a search box that filters results live" \
  --context ./PRD.pdf --context ./mockup.png \
  --project-dir . --yes

# review drafts/<timestamp>/PLAN.md and drafts/<timestamp>/ui_cases/drafted.yaml, then:
qa draft-promote drafts/<timestamp> --project-dir .
```

`--context` is repeatable and accepts a file or a directory (read recursively). Omit
`--yes` to get the two confirmation prompts (cost estimate, then the final write) instead
of skipping them — `--yes` is for scripted/CI use, where someone has already reviewed the
run config. The ticket argument is either inline text or a path to a ticket/PRD/description
file.

Every other command (`qa lint`, `qa plan`, `qa run`, `qa describe`) never imports
`vqa.draft` and has no dependency on `anthropic`, `pypdf`, or `python-docx` — confirmed by
a test that runs `qa draft --help` with none of the `draft` extras installed.

## Why this, why now

Every other command in this engine (`qa lint`, `qa plan`, `qa run`, `qa describe`) is
offline and deterministic: same input, same output, no network call, no model. That's
the whole premise. The one real gap is authoring: a UI case today has to be hand-written
in YAML, because nothing turns "here's a ticket and three screenshots" into a first draft.
`qa draft` fills exactly that gap and nothing more — it does not touch API-side G1–G12
generation (that stays spec-driven, no AI, ever) and it does not run anything itself.

## What this is built on

Two things were read in full before writing this scope, per explicit instruction.

**[QAForge](https://github.com/mdrasul/qaforge)** — an eight-agent, approval-gated
pipeline for GitHub Copilot. It's prompts, not software: every stage (including its API
Contract Validator) asks an LLM to manually check things VQA already checks for free,
deterministically, via `openapi-core`. Nothing here is code worth reusing. Two ideas are
worth keeping: the *numbered-artifact-per-stage* pattern (each pipeline stage produces one
named file, not a running log), and the *requirement → scenario list* shape of its Story
Analyst / Test Case Generator agents.

**Your own `qa-copilot-kit`** — a mature, production Claude Code setup you run on real
GoML client engagements. This is the stronger reference, because it already encodes real
judgment calls under real constraints: effort levels (L0–L3) sized to the task, input
tiers (1 full / 2 partial / 3 black-box / 4 vague), a hard approval loop (`requirement-
analyst` → `test-generator`, STOP, show the plan, ask "Approve?", STOP again), the rule
that a sizing assumption gets checked against a primary source before it's trusted, and the
rule that a paid model call gets its estimated volume disclosed *before* it runs. `qa
draft`'s pipeline below is this loop, adapted to a single non-interactive command instead
of a conversation, and widened to cover the gap your own kit doesn't close yet: it only
classifies ticket text, repo access, or a live recon pass as input. Nothing in it reads an
uploaded PRD, mockup, or sample-data file as a distinct context source. `qa draft` makes
that a first-class input.

## Command shape

```bash
qa draft <ticket.md | "inline description">  \
  --context ./PRD.pdf --context ./mockup.png --context ./sample_responses.json  \
  [--project DIR] [--environment NAME] [--out drafts/]
```

- `<ticket>` — inline text or a path to a ticket/PRD/description file.
- `--context PATH` — repeatable; a file or a directory (read recursively). Anything handed
  over with the ticket: a PRD, a screenshot or mockup, a sample API response, an existing
  Postman collection, a CSV of real test data. Explicit, not a conventional "inbox" folder
  that silently changes behavior if someone forgets what's in it.
- Reads the project's own `qa.yaml`, `openapi.json`, and existing `ui_cases/*.yaml` for
  context, so it doesn't propose a case that already exists.

## Pipeline

**1. Collect and classify.** Every file passed is typed (text / PDF / DOCX / image / CSV
or JSON / other) and sized. The combined input is classified into the same four input
tiers your kit already uses — full ticket with acceptance criteria, partial ticket, black-
box (nothing but a screenshot or a demo), vague — because a one-line "check the new thing"
and a PRD with three mockups attached are not the same job and shouldn't cost the same.

**2. Disclose, then stop.** Before any model call: print exactly what will be read (file
list, types, sizes), how many model calls this costs (normally one — everything batches
into a single request; a large image set may need more), and an estimated token count.
Wait for explicit confirmation (`--yes` for CI; otherwise an interactive prompt). This is
your kit's §2b rule verbatim: a paid call's volume gets stated before it runs, never after.

**3. One bounded model call.** A single request: the ticket/description, every context
file's content (text inlined; PDF/DOCX text-extracted; images sent as image blocks; CSV/
JSON summarized with a pointer to the full file if large), and the project's existing
spec/cases so nothing gets duplicated. The system prompt is `requirement-analyst.md`'s
technique, adapted to produce VQA's own vocabulary instead of prose:

- Acceptance criteria, one testable statement each, plain language.
- Assumptions vs. blocking questions, kept separate — never a silent guess on anything
  that would size the plan wrong (a label's wording is a cheap-to-be-wrong-about default;
  "can logged-out users do this" is not).
- A numbered scenario list.
- For every scenario expressible in VQA's existing step vocabulary (`fill`, `click`,
  `expect_text`, `check_accessibility`, …), a draft `ui_cases` YAML entry. A scenario that
  *can't* be expressed that way is flagged "needs manual follow-up," never forced into a
  bad approximation just to produce output.
- A provenance tag per generated case: which input (ticket line, PRD section, which
  screenshot) justified it, so a reviewer can check the claim instead of trusting it.

**4. Show the plan, not the YAML, first.** Acceptance criteria, scenario list, assumptions,
and any blocking questions print to the terminal and get written to
`drafts/<timestamp>/PLAN.md`. If there are blocking questions, `qa draft` stops here —
there is no approve step until they're answered and the command re-run with that folded
in. Nothing becomes a case file yet.

**5. On explicit approval**, the draft YAML lands in `drafts/<timestamp>/ui_cases/*.yaml`
— never the live `ui_cases/` directly — with a header comment block per file naming its
source(s) and any assumption it rests on.

**6. Promotion is a separate, obviously manual act.** Moving a reviewed file from
`drafts/.../ui_cases/*.yaml` into the real `ui_cases/` is something the person does (a
`qa draft promote <id>` convenience copy is fine, but it's a deliberate second command,
never automatic). From that point it is indistinguishable from a hand-written case — `qa
lint`, `qa plan`, and `qa run` never know or care that it started as a draft.

## Non-goals

- Not a multi-agent orchestration. One command, one model call, one human gate — not
  QAForge's eight roles.
- Does not generate or run Playwright/code outside VQA's own declarative step vocabulary.
- Does not touch G1–G12. API-side generation stays 100% spec-driven, no AI, ever.
- Never writes into the live `ui_cases/`/`cases/` folders itself, and never runs anything
  it drafts.

## Decisions made (confirmed)

- **Lives inside `vqa-engine`** as `qa draft`, clearly separate from the deterministic
  commands — not a separate companion tool.
- **Calls the Anthropic API directly** (needs an API key, same `${secret:NAME}` convention
  as everywhere else credentials appear in this engine) — not dependent on running inside
  a Claude Code session, so it works as a standalone CLI tool for anyone with a key.
- **Context is explicit** via repeatable `--context PATH` — never a conventional folder
  that's auto-scanned.

## Open for implementation

- Which model (cost/quality tradeoff) and whether it's configurable per project.
- PDF/DOCX text extraction library choice (a new dependency either way).
- Exact token-estimate formula for the pre-spend disclosure.
- Whether `qa draft` needs its own `--effort` flag mirroring your kit's L0–L3, or whether
  tier classification alone is enough signal.
