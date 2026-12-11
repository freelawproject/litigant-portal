# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Access to justice portal for self-represented litigants. Django 6.0 with server-rendered components (Django Cotton), Tailwind CSS v4, and Alpine.js for reactivity.

## Current Focus: October SME Review

Getting each court partner's own instance ready for its subject-matter experts to click through: Franklin County Municipal Court (eviction), Arizona (civil traffic), and North Dakota (name change). Production quality: every button/link does something, no placeholders, and court-neutral information where partner-specific data isn't available yet. The date marks when SME review starts, not a ship date.

- [Milestone](https://github.com/freelawproject/litigant-portal/milestone/6) - October SME Review

## Environment Philosophy

`docker-compose.yml` is **local development only** — Postgres (pgvector), Redis, Django, and Caddy on one machine. Production is deployed outside this repo and consumes nothing from this file (see [Production](README.md#production)).

| Environment       | Chat Provider | Config Source                                        |
| ----------------- | ------------- | ---------------------------------------------------- |
| Local dev         | AWS Bedrock   | `docker-compose.yml` + `.env`                        |
| CI tests          | None (mocked) | `tox.ini` — tests mock all providers                 |
| Deploy smoke gate | AWS Bedrock   | `smoke.yml` — `AWS_BEARER_TOKEN_BEDROCK` repo secret |

Model families are curated through `MODEL_MAPPING` and `MODEL_CHOICES` in `litigant_portal/agents/bedrock.py` and selected in admin settings. Unset assistant/fast roles use the first available Balanced/Economy model, currently GPT Terra/GPT Luna; the previous defaults were GPT Luna/Claude Haiku. An unset assistant can fall back from Balanced to Economy; the fast role stays in Economy. Judging is disabled until selected. `site_get_model_target` resolves role preferences to concrete routes. `AWS_REGION` is optional and defaults to `us-east-1`; `BEDROCK_ALLOWED_GEOGRAPHY` is optional and defaults to `US`. Setup commands live under Commands below.

## Commands

**`make lint`, `make test`, `make pre-commit`** — sandbox restrictions prevent Claude from running these Docker- and Postgres-backed targets. Mitch runs the full lint/test workflow as part of his own process. A single post-commit mention is plenty; don't re-prompt about it across the commit/PR steps.

**DB-free fast tests** — when `.tox/fast` exists _and_ is current, Claude can run a focused test directly with `SECRET_KEY=x DEBUG=true .tox/fast/bin/pytest <path>`. Both variables mirror `tox.ini`: settings refuse to load without `SECRET_KEY` when `DEBUG` is off, and with `DEBUG` off the HTTPS redirect answers every test request with a 301. **Existence is not enough:** the env is built from `uv.lock`, and a stale one fails at import (`ModuleNotFoundError`) rather than reporting a test failure. After any dependency change, `tox -e fast --recreate`. Use that suite for a real RED→GREEN cycle on non-DB units: write the focused test, run it and confirm that it fails for the expected reason, implement the change, then rerun it to green. Tests marked `postgres` require `make test` and Docker. The fast marker filter is not a complete database-isolation boundary: unmarked tests may still use Django's database, so run only focused tests already known to be DB-free through this path.

**Architecture diagrams** — after editing any `docs/architecture/*.drawio`, run `make diagrams` to regenerate its `.drawio.svg` render, and commit both files. It re-exports only sources newer than their render, because draw.io stamps a random id into every SVG and a blanket regenerate is pure diff noise. Claude must run it outside the sandbox: the draw.io CLI is an Electron app, and Electron aborts at startup (`bootstrap_check_in … Permission denied`, then `SIGTRAP`) when the macOS sandbox denies it a Mach port. Before re-exporting, check the source with `xmllint --noout <file>.drawio`. draw.io renders a malformed file (for example, `--` inside an XML comment) only up to the error and reports no failure, so a broken diagram exports looking half-empty.

**Tooling is OS-agnostic.** Scripts and `make` targets must work on both macOS and Linux; the rules are in [CONTRIBUTING.md](CONTRIBUTING.md#dev-tooling-runs-on-macos-and-linux).

**Name tooling after what it works on, not where it first ran.** The docassemble script was named for the local "bench" it first drove, and needed renaming (#1270) once it also deployed to QA and the courts. Script and target names should still fit when the tool reaches its next environment.

- **Use the words devs use, not the framework's.** `make translation-files` says what changes; Django's `makemessages` doesn't. Name the framework command in the target's help text instead.
- **A `make` target is a noun when it builds something, a verb when it does something.** Make is already the verb: `make translation-files` builds the `.po` files, while `make interview-deploy` acts on an instance and has no artifact to name.

### Local Development (Docker)

```sh
cp .env.example .env        # Add your AWS_BEARER_TOKEN_BEDROCK
make docker                 # Start dev environment
make docker-bash           # Shell into container
make docker-down            # Stop containers
make docker-up-build        # Rebuild the image, then start — after a dependency change
```

**`make docker-down` does not rebuild.** It stops containers; the next `make docker` reuses the same image. When `uv.lock` or `pyproject.toml` has moved (a pull, a branch switch), use `make docker-up-build` — the Dockerfile installs dependencies in an early layer keyed on those two files, so nothing picks up a lockfile change without it. Symptom of skipping it is the same `ModuleNotFoundError` the stale tox env gives. `make docker-clean` is **not** the fix — it drops volumes and takes the Postgres data with them.

**Dev URL:** `http://localhost` (or `http://portal.localhost`). Caddy runs on port 80 — **not** `:8000`. The `:8000` is the container-internal gunicorn/runserver port that Caddy proxies to (see `docker/caddy/Caddyfile`).

### Testing & Linting

```sh
make test                   # Run the test suite in the Docker container (requires `make docker`)
make lint                   # Lint and format all code (via pre-commit)
```

## Pre-commit Hooks

Pre-commit runs automatically on commit. Key hooks:

- **ruff** - Python linting/formatting
- **djlint** - HTML template linting (errors only, no auto-formatting)
- **prettier** - JS, JSON, CSS, Markdown, YAML formatting
- **csp-inline-check** - Blocks inline event handlers (CSP compliance)

Run all hooks manually: `pre-commit run --all-files`

**Note:** djlint runs in **lint-only mode** (no auto-formatter). Its formatter was mangling template tags inside HTML attributes — the manual conventions that replace it live in the global `django-templates` skill (see Template Formatting below).

### Before Committing

Mitch runs this before commits (especially after rebases or batch edits) — it's his routine, not a step Claude needs to prompt:

```bash
make pre-commit   # lint → test, short-circuits if lint fails/fixes anything
```

Equivalent to `make lint && make test`. If lint auto-fixes files, the target stops before tests — re-stage the changes and re-run. The name mirrors the `pre-commit` hook tool intentionally — same concept, different invocation surface.

### Template Formatting

No auto-formatter for `.html` templates — djlint runs lint-only. **Load the global `django-templates` skill before writing or editing any template**; it holds the full Prettier-inspired conventions (attribute wrapping, template-tags-stay-on-one-line, self-closing, quotes, blank lines). A custom Prettier/Cotton plugin is a WIP to replace the manual rules — LP is its home.

## Content style (user-facing copy)

Rules for authoring user-facing content — corpus YAML, UI strings, and prompt layers that shape chat output.

**The corpus is one tree, `litigant_portal/corpus/`.** It is read by `app/selectors/corpus.py` and synced into database rows by `sync_corpus`; the public flow pages and the chat assistant both render from those rows. It is a court-scoped tree plus a shared variable glossary and `forms/`, hand-maintained and validated at startup by the `checks.corpus` Django system check. A `corpus/` change reaches the page only after `sync_corpus` runs (locally the Docker entrypoint runs it at startup; on deployed instances the deploy workflow runs it).

The rules below apply to everything you author in it:

- **No em-dashes.** Use a period, comma, colon, or parentheses instead. Em-dash-heavy prose reads as AI-generated and undermines user trust (legal review, #620). Dev-facing text (code comments, docs, commit messages) is exempt.
- **Corpus info bodies: one line per paragraph.** The renderer pipes `body` through Django's `linebreaks`, so every newline becomes a `<br>` — hard-wrapped prose breaks mid-sentence on the page. Separate paragraphs with blank lines; never wrap a paragraph across source lines.
- **Dash-prefixed lines** (`- item`) render as visual line-broken lists (not semantic `<ul>`) until #518 adds rich text to info bodies. Links in body prose are not supported yet (#518) — route them through the corpus `resources`/`contacts` sections instead.
- **Never label resources or forms "official."** Courts reserve "official" for institutionally designated things — ND's own site uses it only for official county newspapers, the official record of the Court, and to disclaim that Self Help Center forms "aren't official court forms" (#646). Attribute instead of anointing: say whose page or form it is ("the North Dakota Legal Self Help Center's name-change page").
- **Solve directly; escalate to legal aid sparingly.** LP's job is to answer the litigant's question and resolve their issue directly wherever it can (explain the process, the deadlines, how a step works, what to bring). Route to legal aid only when (a) we genuinely can't help — a case-specific legal _judgment_, the UPL boundary ("will this defense win for me") — or (b) the issue is serious enough to require it (illegal lockout, imminent set-out, safety). Don't tell users to "get a lawyer" or "call an attorney": whether legal aid then brings in an attorney is _their_ call, not ours. Our audience is self-represented on a phone precisely because an attorney isn't within reach, so a reflexive "see a lawyer" tells them the tool can't help them (#611).

## Review requests and CODEOWNERS

CODEOWNERS puts **every** owner on **every** PR, but the ruleset requires only **one** approval to land. So a PR showing several pending reviewers is the normal state, not drift.

**Don't flag an unassigned PR for having outstanding reviewers.** Flag it only when:

- Mitch is in the PR's **`assignees`** field — check `assignees`, _not_ `reviewRequests`. CODEOWNERS fills `reviewRequests` on every PR, so it carries no signal; `assignees` means the PR is his to move. Or
- it has been **waiting on Mitch for more than a day** — his review is the one outstanding and nothing else is blocking it

**Never flag these, even when they match the rules above:**

- **A review another code owner started is theirs to finish.** Once a teammate has reviewed the PR or assigned it to themselves, the other code owners leave it, unless that teammate asks one of them for input directly or the PR has had no activity for 2 work days.
- **A draft PR is draft on purpose.** No code owner needs to review it until it's marked ready for review, or until the author asks one of them directly.

These are the team's conventions for code owners. Guest devs and volunteers aren't bound by them; they adapt during a short stint.

Everything else is noise. This applies to the morning briefing, board audits, and any PR sweep.

The review hand-off itself — who holds the PR at each step, and who merges — is contributor-facing and lives in [CONTRIBUTING.md](CONTRIBUTING.md#review-the-assignee-is-the-baton). Don't restate it here.

## Issue creation

See [`docs/wiki/issue-conventions.md`](docs/wiki/issue-conventions.md) for the full label color scheme and template rationale.

New issues use the templates in `.github/ISSUE_TEMPLATE/`. Blank issues are disabled in `config.yml`, so the web UI forces a template; the CLI must opt in via `--template`.

| Template          | Auto-label    | Use for                                                                          |
| ----------------- | ------------- | -------------------------------------------------------------------------------- |
| `bug-report.yml`  | `bug`         | Something broken — environment + accessibility-impact (optional)                 |
| `enhancement.yml` | `enhancement` | Improvement or change — problem + what you'd like + mockups (optional)           |
| `task.yml`        | `task`        | Chore, refactor, docs, infra, tech debt — what + why (optional) + DoD (optional) |
| `qa-round.yml`    | `qa`          | QA round — request side + findings side, two halves in one issue                 |

**No title prefixes** — the auto-applied label carries the type signal. Filers can layer additional labels at creation (e.g., `tech-debt`, `frontend`) or during triage.

**Priority and size are not in the templates** — they're assigned by the team during sprint grooming, not by the filer.

**Security vulnerabilities** route through `SECURITY.md` at the repo root, which points to FLP's VDP (`https://free.law/vulnerability-disclosure-policy/`). The GitHub "Report a security vulnerability" chooser entry picks up `SECURITY.md` automatically.

When filing from the CLI:

```bash
gh issue create --template bug-report.yml
gh issue create --template enhancement.yml
gh issue create --template task.yml
gh issue create --template qa-round.yml
```

**Prefilled forms (`make file-issue`).** `gh issue create` can't post to our YAML issue _forms_ non-interactively — it only fills the legacy free-text body, so structured fields and auto-labels are lost. Until `gh` supports forms, `make file-issue` turns a self-describing content blob into a prefilled issue-form URL (opens a browser, or prints the URL when open is unavailable, e.g. in a sandbox). The blob declares its own `type:` and `title:`, then one section per template field id (`[what]`, `[why]`, `[dod]` for a task; `[problem]`, `[proposal]` for an enhancement — match the ids in `.github/ISSUE_TEMPLATE/`):

```bash
make file-issue <<'EOF'
type: task
title: Short, specific title

[what]
What needs to change.

[why]
Motivation.
EOF
# or: make file-issue FILE=issue.md
```

Field ids are validated against the chosen template — a section that doesn't match (wrong field or wrong template) warns and would render blank. The label is applied by the template; set assignee/priority/size in the browser. See `scripts/file_issue.py` for the full format and accepted type aliases.

### Check for overlap before filing

**Before drafting any issue, search for existing issues that already cover it, in whole or in part.** Search open and closed issues by keyword, and read the parent epics the new work would sit under. A manual checklist, a parked decision, or a closed issue's leftover scope often already holds part of the work.

**Resolve each overlap in the draft itself.** For every overlapping issue, the draft says which of these applies, and why:

- **Amend** the existing issue instead of filing, when it already covers the work.
- **Edit** the existing issue's scope, when the new issue takes over part of it (say what moves).
- **Split**, when the existing issue mixes this work with something else.
- **Link only**, when they relate but don't overlap.

**An issue someone else filed is edited only with the go-ahead of the person directing the work.** The draft proposes the change; that person decides.

## Work tracking

Contributor-facing docs are canonical — don't restate them here:

- **Board, iterations, statuses, assignment:** [CONTRIBUTING.md](CONTRIBUTING.md#how-work-is-tracked)
- **Where priority and size live, and why the board mirrors them:** [docs/wiki/issue-conventions.md](docs/wiki/issue-conventions.md#where-priority-and-size-live)

**Sprint mapping.** LP iterations are numbered and dated; the web team names its sprints by letter/artist. When someone references "Sprint F" or an artist name, translate to the matching LP Iteration through the sprint-map crosswalk (JI-team record kept outside the repo; the board/vault tooling holds the current copy), then pull the work from #75 + git. The crosswalk is LP-specific, so it lives here rather than at the org level.

## Sizing & estimation

The compact rules (sizing history, anchors, and calibration records are JI-team material, kept outside the repo):

- **Scale:** XS 0.5 (~1–2h) · S 1 (half day) · M 3 (1–2 days) · L 5 (3–4 days), calibrated to AI-assisted effort. Size is the one human input; the board derives Estimate.
- **Size the work, not the diff** — a one-line fix after three days of debugging isn't an XS; a 600-line mechanical rename can be. Incident work: size the diagnosis. Count off-repo work (content authoring, infra, verification).
- **XL is a flag, not a size** — split into sub-issues before it enters a sprint.
- **P0 is fires only** — must ship today and/or prod is down. Never "important."
- **When in doubt, size smaller**, note the reasoning in the issue, and let iteration review correct the scale. An estimate is a forecast, not a promise.

## Architecture

**Open contracts:** design partner-facing data surfaces (corpus schemas, file formats, API shapes) around explicit validated contracts, never around a particular producer or tool. Validation at the boundary enforces conformance; how the data was produced stays on the producer's side. The worked example is the Topic Flow corpus — see the `topic_flow/schema.py` module docstring. Apply the same pattern to new surfaces (ingestion, search).

### Code Layout: domain below, surface above

**The data layer groups by domain; everything a user touches groups by surface.** Models and their utilities get reused across many pages, so they're organized around the data. Endpoints and templates serve exactly one page, so they're organized around that page.

**By domain** — `models/`, `selectors/`, and `services/` each carry one module per domain, and the three agree on module names:

| Domain        | Holds                                                                                                                   |
| ------------- | ----------------------------------------------------------------------------------------------------------------------- |
| `site`        | Global site settings and court config                                                                                   |
| `topic_flow`  | Guided page URL kwargs and briefcase grouping (selectors only; models, reads, and writes live in `state/`)              |
| `corpus`      | Corpus schemas, YAML loading, and sync into `topic_flow` rows (selectors + services only; no models module)             |
| `user`        | Identity, profile, and group membership toggles                                                                         |
| `upload`      | Attachment upload and its helper logic                                                                                  |
| `bedrock`     | Account catalog selectors and external-metadata invalidation services; curation and routing live in `agents/bedrock.py` |
| `chat_engine` | Threads, messages, streaming                                                                                            |

**`litigant_portal/state/` owns facts and flows.** It sits beside `app/` and holds the topic, flow, form, variable, and answer models (under Django's `app` label), their selectors and services, the Docassemble client, and the pure core: `reducer.py` decides how an action changes stored facts, and `projector.py` computes what applies and what is unfinished. Chat, guided pages, review, and prefill all read `flow_state` and write through `state/services.py`. Module ownership is in [`state/README.md`](litigant_portal/state/README.md).

**Never name a data-layer module after the page that consumes it.** Site settings apply app-wide; topic utilities serve both the admin editor and the public flow page. Naming either one `admin` mislocates it the moment a second caller shows up — which is exactly what happened to the module this layout replaced.

**Naming:** services and selectors are `{model_name}_{action}` — `site_get`, `topic_create`, `user_identity_merge`, `user_upload_llm_parts`. Allow some liberty when a utility genuinely implicates two models equally. Anything not part of a module's public surface takes a leading underscore. Single-row selector verbs encode miss behavior: `*_get` raises on a missing row, `*_find` returns None — pick the verb by how callers treat a miss.

**Reads are selectors, writes are services.** `user_list` reads, so it's a selector; `user_court_admin_toggle` writes, so it's a service.

**Cross-layer constants get their own module**, so no domain module has to import a constant out of another one: cache keys in `app/cache.py`, group and permission names in `app/permissions.py`. Each is read, written, and invalidated from a different layer, and anchoring one to any single consumer makes the other two reach sideways for it.

**Cached database reads are invalidated at commit, never before.** A selector that caches wears a `timeout=None`, and every service that writes the same rows wears `@busts_cache(KEY)` from `services/utils.py`. Deferring the delete to commit is the whole point: an immediate delete lets a reader on another connection repopulate the key with the pre-commit value, and nothing busts it a second time, so the stale copy is permanent. The same rule binds management commands — `transaction.on_commit`, not a bare `cache.delete`.

Bedrock catalog metadata is external to database transactions: complete snapshots expire after one hour, partial snapshots after five minutes, and discovery failures after one minute. Complete and partial snapshots refresh on request after 55 and four minutes respectively, while concurrent readers can reuse the unexpired snapshot. Access-related invalidation signals a refresh; atomic cache guards limit refresh starts to once per minute per credential/configuration fingerprint. Failed refreshes fail closed without stale fallback. Discovery failures retain safe error codes without provider messages or credentials.

**Permissions.** Four tiers: Superuser → FLP Staff → Court Admin → App user, each managing only the tiers below it (#1135). Admin access is the `app.manage_site` and `app.manage_app_users` permissions, carried by the `FLP Staff` and `Court Admins` groups (provisioned by a `post_migrate` receiver in `signals.py`); who may manage whom is `user_tier` in `selectors/user.py`. Check permissions with `request.user.has_perm(...)` in views and `{% if perms.app.manage_site %}` in templates — don't wrap either in a selector. Page views use Django's `@permission_required(..., raise_exception=True)`; the JSON API keeps its own `manage_site_required` / `app_user_admin_required` decorators, because the built-in renders an HTML 403 where those endpoints must return a JSON body. These are deliberately separate from the auto-generated `add/change/delete/view` permissions that gate Django admin. Full reference: [`docs/wiki/permissions.md`](docs/wiki/permissions.md).

**`app/topic_flow/` is not a data-layer module.** It's the row-based page engine: `rows.py` renders the components `state/` projects from the `litigant_portal/corpus/` rows that `sync_corpus` writes (see Content style above), and `downloads.py`, `deadlines.py`, `contacts.py`, `resources.py` and `formatting.py` are the pure helpers behind it. The data layer for those rows is `state/`; `selectors/topic_flow.py` and `views/topic_flow.py` are what remains under `app/`. Different things sharing a name; always import them absolutely.

**By surface** — views, templates, JS, and the URL pattern lists:

- **`views/pages.py`** — views that render a page. Keep them thin; let endpoints do the work so pages stay reactive.
- **`views/<surface>.py`** — one module per surface (`admin`, `assistant`, `design_system`, `topic_flow`). A surface's page view lives here too when it has endpoints of its own: the guided page sits in `topic_flow` beside its download, interview and confirm endpoints. Not every surface needs one.
- **`templates/pages/<surface>/`** — that surface's templates. Shared UI becomes a Cotton component under `templates/cotton/`, never a copied partial.
- **`static/js/<surface>.js`** — that surface's Alpine components; cross-cutting ones live in `components.js`.
- **`urls.py`** — one pattern list per group (`app_patterns`, `assistant_patterns`, `admin_api_patterns`), each `include`d under its own namespace.

**`utils.py`** — any package may carry one for helpers shared across its own modules, like the JSON permission decorators in `views/utils.py`.

A `library` domain (importing court and topic configs from the content library) is planned but does not exist yet — its absence is deliberate, not an oversight.

### Front-End Principles

When choosing how to implement UI behavior, follow this priority order:

1. **Django/Cotton + HTML/Tailwind first** — solve it server-side or with semantic HTML + CSS before reaching for JS. Cotton components, Django template logic, Tailwind utilities, native elements (`<details>`, `<dialog>`, CSS animations) cover most needs.
2. **Alpine.js is reactivity only** — show/hide, toggle, event binding, dynamic attribute binding. Alpine should not contain rendering logic, layout decisions, or anything that HTML/CSS can handle.
3. **Named components, dot-paths only** — CSP build requires `Alpine.data()` registrations. No inline expressions in templates. Pre-compute values as getters/methods.
4. **`data-*` attributes for config** — pass Django values to Alpine via `data-*` attributes, read them in `init()`. Never use `x-init` assignments or pass `$event` to handlers (Alpine auto-passes it).
5. **Reference repos** — [CourtListener](https://github.com/freelawproject/courtlistener) and [free.law](https://github.com/freelawproject/free.law) have solved most Django + Alpine + CSP patterns at scale. When hitting a seemingly blocking JS/Alpine problem, check those repos for working patterns before inventing a new approach.

**Layout stability (WCAG + mobile-first):**

Chat, home and the topic flow share one frame (`frame_base.html` → `c-organisms.site-frame`, #988): **sticky site header → left region · content · right region**. From `xl` up the regions sit beside the content; below `xl` they're popover drawers opened from the header. The regions keep their place on every framed page and show an empty state when a page has nothing for them yet, so the frame never shifts when state changes.

- **No mode-switching layouts.** Never toggle between completely different DOM structures based on state (e.g., hero vs. chat mode). Users with cognitive or motor disabilities rely on consistent placement of controls and landmarks.
- **Mobile-first and responsive**, but layout stability for WCAG always wins over visual flair. Buttons, links, and navigation stay in predictable locations across all views and states.
- **Inputs flow with content** — don't pin chat inputs to the viewport bottom. Follow conversation UX: the input lives at the end of the message flow.

**Patterns from the CSP migration** — promoted to the org level; see `~/flp/CLAUDE.md` Alpine section (pre-compute getters, CSS-over-Alpine animation, flat getters, no `!`/`x-model`, spread-flattens-getters).

### Component System (Django Cotton + Atomic Design)

Components live in `litigant_portal/app/templates/cotton/` using Atomic Design hierarchy:

```
litigant_portal/app/templates/cotton/
├── atoms/      # Basic elements: alert, auto_dismiss, badge, button, checkbox, eyebrow, icon, input, link, nav_link, search_input, select
├── molecules/  # Combinations: auth_status, briefcase_fact, contact_card, empty_state, flow_section_* (fact_gather, ics, info, packet, resources, summary, vcf), form_errors, form_field, form_field_select, logo, search_bar, site_menu, toast_container, topic_card, user_menu
└── organisms/  # Complex sections: auth_layout, briefcase_panel, header, hero, site_frame, topic_grid
```

**Syntax:** `<c-atoms.button>`, `<c-molecules.logo>`, `<c-organisms.header>`

Style guide available at `/style-guide/` during development.

**Component & style discipline:** compose from existing components first, extend with a prop when one is almost right, and add new components or theme tokens only when nothing combines. Components live in `litigant_portal/app/templates/cotton/`, theme tokens in `litigant_portal/app/src/main.css`. Check a component's props (variants, sizes, `href`, `full_width`, `class` passthrough) before assuming it can't do the job.

**Atomic design check (both directions):** After any template or component change:

- **Top-down:** Are templates composing existing atoms/molecules/organisms? No hand-rolled HTML that duplicates a component.
- **Bottom-up:** Are there repeated patterns across templates that should be _extracted_ into new components? If two templates share the same HTML structure (same tags, classes, layout), that's a missing molecule or organism.
- **Style guide:** Does `litigant_portal/app/templates/pages/style_guide.html` need updating? New components, new props, or changed behavior should be reflected there.

**Component rules** — reasoning and tradeoffs in [`docs/wiki/frontend-design-principles.md`](docs/wiki/frontend-design-principles.md):

- **Extract on the second use.** First use, write it inline. Second use, extract — a copy-paste _is_ the second use. Never extract for an imagined third.
- **Tier by composition, not size.** An atom is one element carrying a design or accessibility decision. A molecule is atoms plus the layout that gives them one job. An organism is a page section composed of molecules. When it's genuinely ambiguous, take the lower tier.
- **Variants or separate components?** One component with variants when a change to one should propagate to the others (`button variant="primary|secondary"`). Two components when the only thing they share is looking alike today.
- **Primitives own accessibility.** Buttons, links, form fields, and icons go through their atoms. A raw `<button>` inherits none of the WCAG floor those atoms carry.
- **The style guide is part of the change, not follow-up.** Adding a component adds its `style_guide.html` entry in the same commit. Deleting one removes its entry _and every `<c-...>` reference to it_ in the same commit — a dangling reference is a runtime error on whatever page renders it, and it won't surface until someone opens that page.

### State Flow

Django renders initial state, Alpine.js handles client-side reactivity. All components use named `Alpine.data()` registrations (CSP build requirement — no inline expressions):

```html
<div x-data="userMenu">
  <!-- Alpine handles UI state via dot-path properties, Django handles data -->
  <button x-on:click="toggle" x-bind:aria-expanded="open">Menu</button>
</div>
```

### Tailwind v4 CSS

CSS-based configuration in `litigant_portal/app/src/main.css` with `@theme { }` blocks. No `tailwind.config.js` needed.

Build: `tailwindcss -i litigant_portal/app/src/main.css -o litigant_portal/app/static/css/main.built.css` (or `make css`)

## Critical Constraints

### CSP Compliance (Content Security Policy)

No inline event handlers (org CSP mandate) — use Alpine directives (`x-on:click="doSomething"`, never `onclick=`). Enforced by the `csp-inline-check` pre-commit hook.

### Alpine.js (CSP Build - Local)

Using Alpine.js **CSP build** (`@alpinejs/csp` v3.14.9). Local files, no CDN. The CSP build replaces Alpine's expression evaluator with pure dot-path resolution — no `eval` or `new Function()`.

**Constraint:** Every directive value must be a simple property name, method name, or dot-path (e.g., `isOpen`, `toggle`, `msg.content`). No ternaries, concatenation, object literals, optional chaining, or inline assignments. Push all logic into `Alpine.data()` getters/methods.

**Files:**

- `litigant_portal/app/static/js/alpine.min.js` - Minified (production)
- `litigant_portal/app/static/js/alpine.js` - Non-minified (debug mode, auto-selected when `DEBUG=True`)
- `litigant_portal/app/static/js/components.js` - Named `Alpine.data()` components (autoDismiss, userMenu, devMenu, etc.)
- `litigant_portal/app/static/js/chat_engine.js` - Chat engine components (chatApp, chatUsage) with pre-computed properties
- `litigant_portal/app/static/js/admin.js` - LP admin dashboard component (adminApp)

**`x-html` usage:** Still used for chat messages. Safe because `renderMarkdown()` runs everything through `escapeHtml()` before applying markdown transforms, and content is pre-computed in JS (`message.html`). Tool call/result cards (`message.callHtml` / `message.resultHtml`) are rendered server-side by Django templates before shipping over SSE.

### Form Fields Pattern

**Always use `<c-molecules.form-field>` for form inputs.** This component handles:

- Label + input + error message layout
- `aria-invalid="true"` when errors present
- Help text and error message display

```html
<c-molecules.form-field
  label="Email address"
  type="email"
  name="email"
  id="id_email"
  placeholder="you@example.com"
  required
  autocomplete="email"
  value="{{ form.email.value|default:'' }}"
  help_text="We'll never share your email"
  :errors="form.email.errors"
/>
```

## AI Chat Feature

**There is one chat.** Don't say "v1" or "v2" — the prompt-backed chat is gone and the model-backed one is simply _chat_. Some older issue titles still carry "v2 chat" (#668, #715, #755–#762); that's historical naming, not a live distinction.

The portal runs on a general-purpose chat engine (threads, streaming, tool-calling loop, uploads) with all domain behavior packaged as agents. Agent authoring guide: [docs/ai-tooling/AGENT_DEV_GUIDE.md](docs/ai-tooling/AGENT_DEV_GUIDE.md) · uploads: [docs/ai-tooling/UPLOAD_SYSTEM.md](docs/ai-tooling/UPLOAD_SYSTEM.md).

### How It Works

1. **Alpine.js** (`chatApp` in `chat_engine.js`) POSTs the message to `/api/agents/assistant/stream/`
2. **Django** (`services/chat_engine.py`) runs the agent loop — LLM turns plus tool calls — and streams SSE events (`thread`, `content_delta`, `tool_call`, `tool_response`, `state`, `briefcase_changed`, `done`, `error`) via `StreamingHttpResponse`
3. **Alpine.js** updates the UI progressively as events arrive
4. Thread list/history/usage and uploads live under the same `/api/agents/assistant/` namespace, bound in `views/assistant.py`

No WebSockets, no Django Channels - just SSE over standard HTTP.

### LLM Provider

Using **LiteLLM**. All models are served through AWS Bedrock (credential: `AWS_BEARER_TOKEN_BEDROCK`). `site_get_model_target(role="assistant")` resolves the Site's preference to a concrete route, preferring Balanced and falling back only to Economy when unset. `MODEL_MAPPING` and `MODEL_CHOICES` in `agents/bedrock.py` define the enabled families and tier order; portal selectors discover account availability and build versioned labels. Direct `chat_stream` callers can supply a strict model-string override for evaluations, while HTTP callers use site settings.

## Key Files

| File                                                   | Purpose                               |
| ------------------------------------------------------ | ------------------------------------- |
| `litigant_portal/settings.py`                          | Django + Cotton + CSP + Chat config   |
| `litigant_portal/app/src/main.css`                     | Tailwind v4 source + theme tokens     |
| `litigant_portal/app/static/js/alpine.js`              | Alpine.js CSP build (debug)           |
| `litigant_portal/app/static/js/alpine.min.js`          | Alpine.js CSP build (production)      |
| `litigant_portal/app/static/js/components.js`          | Named Alpine.data() components        |
| `litigant_portal/app/static/js/chat_engine.js`         | Chat engine Alpine components         |
| `litigant_portal/agents/`                              | Agent framework (base, tools, agents) |
| `litigant_portal/state/`                               | Facts, flows, reducer, and projector  |
| `litigant_portal/app/templates/cotton/`                | Component library (Atomic Design)     |
| `litigant_portal/app/templates/pages/style_guide.html` | Style guide page                      |
| `litigant_portal/app/views/`                           | Main views                            |

## Database

PostgreSQL with the **pgvector** extension. Locally it's the `pgvector/pgvector:pg17` service in `docker-compose.yml`; pgvector is included so vector similarity search is available for future semantic/RAG features.

### Reset Data (Demo Mode)

```bash
docker compose down -v && docker compose up
```

## Versioning

All frontend assets are local files, not CDN.
