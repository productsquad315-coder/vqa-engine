# `qa recon` — exploratory mode, scoped

Status: **implemented** (`qa recon`). Scopes the one input shape `qa draft` still doesn't
cover: a live, running app with no ticket and no attached files — just a URL. Directly
grounded in two things already reviewed this session: the "AI decides what should be
tested, Playwright executes it, your workflow decides whether the output is acceptable"
framing, and your own `qa-copilot-kit`'s `recon-agent` (`.claude/agents/recon-agent.md`),
which already names this exact input shape as Tier 3 ("a staging link or a demo, no
ticket, maybe no repo") and already draws the line this design follows: recon maps what's
there and labels guesses as guesses; deciding what to test from that map is a separate
step, done afterward, by something else.

## What this is not

Not a second AI feature. VQA has exactly one deliberate exception to "no AI at run time"
(`qa draft`), and this doesn't add a second one. The crawl itself — visiting pages,
reading the DOM, taking screenshots — is mechanical, deterministic, and needs no model
call at all; it's built on the same Playwright/Chromium infrastructure `execution/ui.py`
already uses for the browser checks, run the same way (headless, a fresh context, no
state leaking between pages). The one model call downstream is still `qa draft`'s own,
unchanged — recon only produces a new *kind of context* to hand it, the same way a PRD or
a screenshot already is.

## Shape

**1. `qa recon <url>`** — deterministic, no AI, no network call to any model. Crawls the
given URL and same-origin pages reachable from it by following real `<a href>` links only,
writing a structured report plus one screenshot per page to
`recon/<timestamp>/`:

```bash
qa recon https://staging.example.com
# -> recon/2026-10-05_143000_alex/REPORT.md
#    recon/2026-10-05_143000_alex/screenshots/*.png
```

**2. A person reads the report.** It says what each page appears to contain — forms,
buttons, nav links, anything that looks like an AI surface (a chat box, a search field,
an "ask" button) — and nothing about what the app is *supposed* to do, because the crawl
has no way to know that. Exactly `recon-agent.md`'s own rule: *"Do not: guess at backend
behaviour, invent expected values, or write a test plan."*

**3. The report becomes `qa draft` context, like any other file:**

```bash
qa draft "explore this app and suggest test scenarios" --context recon/2026-10-05_143000_alex/
```

`qa draft --context` already accepts a directory and reads every file under it (the
report, every screenshot) — recon needed zero changes to `qa draft` itself to plug in;
it just produces a shape that input already understood. The existing cost disclosure
("X files, 1 model call, ~$Y") and approval prompt become the real checkpoint between
"here's what's on the site" and "here's what it costs to turn that into a test plan" —
the report and screenshots are sitting on disk, reviewable, before anything is sent
anywhere.

## Safety rules (non-negotiable, not configurable)

- **Follows `<a href>` links only.** Never clicks a button, never fills or submits a
  form, never types into an input. A crawler that can only navigate via real hrefs cannot
  accidentally delete, mutate, or submit anything on a live app — safe by what it's
  structurally unable to do, not by a heuristic guessing what's "probably fine" to click.
  This was the explicit, confirmed decision over a broader "try safe-looking
  interactions" mode: there's no trustworthy way to tell a cosmetically safe-looking
  button from one secretly wired to a mutating action.
- **Same-origin only.** Never follows a link to a different domain.
- **Hard caps.** A default page-count limit and crawl depth (configurable via
  `--max-pages`/`--max-depth`, sane defaults so a huge site doesn't run away unbounded).
- **No authentication.** Recon only sees what's reachable while logged out. An
  authenticated flow is out of scope for v1 — same limit `recon-agent.md` already names
  ("cannot confirm server-side validation without API access").
- **No interpretation of what a page is *for*.** Recon records what's observable
  (a form with these fields, a button with this label, a textarea near a button labeled
  "Send") without guessing "this is a login form" or "this is an AI chat widget" — that
  judgment is `qa draft`'s job downstream, which has the full page content and can reason
  about it; a crawl-time heuristic guessing wrong would just be a confident-sounding
  wrong label baked into the report before a human even sees it.

## What gets captured, per page

- Page title and URL.
- Every form: its fields (name, input type, whether marked required in the HTML), and
  its submit button's label.
- Every link followed (and why a link was *not* followed: a different origin, over the
  depth/page cap, or not an `<a href>` at all).
- One full-page screenshot.
- Console errors seen while the page loaded (reusing the exact same detection
  `execution/ui.py`'s page checks already do) — a recon pass is also a free, incidental
  pass over whether pages even load cleanly.

## Known v1 limits

- Misses anything behind a login, a client-side-only route Playwright's load event
  doesn't trigger navigation for, or content that only appears after an interaction
  (search, filter, "load more") — all out of scope by the passive-only safety rule above.
- A single-page app whose "pages" are all one URL with client-side routing needs its own
  investigation before this is useful there; the v1 crawl model (follow `<a href>`,
  same-origin) assumes traditional multi-URL navigation.
- No JavaScript-rendered content is specially handled beyond Playwright's normal page-load
  wait — consistent with how the rest of VQA's browser layer already works, not a new
  limitation introduced here.

## Non-goals

- Does not call a model. The crawl is 100% deterministic.
- Does not write a test plan or acceptance criteria itself — that's still `qa draft`,
  unchanged, fed by this as context.
- Does not attempt authenticated crawling, interaction-based exploration, or any kind of
  "safe-looking click" heuristic — explicitly decided against, not merely deferred.
