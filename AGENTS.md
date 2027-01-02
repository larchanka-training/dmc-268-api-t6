# AGENTS.md — dmc-268-api-t6

## Project

AI Code Reviewer, backend (`dmc-268-api-t6`) — FastAPI service for the code-review
product; serves the Vite/React frontend (`dmc-268-ui-t6`).

## Stack

FastAPI, SQLAlchemy 2 (async), Alembic, Pydantic 2, httpx, pytest, uv, Python 3.13.

## Non-negotiables

<!-- SYNC: mirrors .agents/rules/backend.md §1 (transaction rule: §3.4); the rules file is authoritative — change both together -->

- Always use uv for dependencies and running tools (never pip/poetry).
- Never `--no-verify`.
- Run the gates before claiming done without errors or new warnings: `uv run ruff check .`,
  `uv run ruff format --check .`, `uv run mypy .`, `uv run pytest` (criteria for
  zero warnings and `ruff` rule rationale: `.agents/rules/backend.md` §4).
- No new dependency without a line in the PR body (`uv add`, commit `uv.lock`).
- Never edit files owned by another open PR without a comment there.
- No DB transaction spans an LLM or GitHub call; network calls happen outside the
  transaction boundary.
- User docs (the UI repo `docs-site/content/docs/`) follow `docs/CONTRIBUTING.md` §8: a PR that
  changes user-visible behavior links a UI PR or issue; the core pages change only with an
  explicit review.

## Commands

<!-- SYNC: mirrors .agents/rules/backend.md §2; the rules file is authoritative — change both together -->

| Task          | Command                                         | Source |
| ------------- | ----------------------------------------------- | ------ |
| Env setup     | `cp .env.example .env`                          | main   |
| Install       | `uv sync`                                       | main   |
| Dev server    | `uv run uvicorn app.main:app --reload`          | main   |
| Lint          | `uv run ruff check .`                           | main   |
| Format        | `uv run ruff format .`                          | main   |
| Format check  | `uv run ruff format --check .`                  | main   |
| Typecheck     | `uv run mypy .`                                 | main   |
| Test          | `uv run pytest`                                 | main   |
| Local infra   | `docker compose up -d`                          | main   |
| Migrate       | `uv run alembic upgrade head`                   | main   |
| New migration | `uv run alembic revision --autogenerate -m "…"` | main   |

## Layout

Clean Architecture, module-first. Target layout (`docs/BACKEND_ARCHITECTURE.md`):
`app/bootstrap`, `app/common`, `app/modules/<m>/{domain,application,infrastructure}` and
`app/entrypoints/`; dependency rule `entrypoints → application → domain`. On `main` today the
modules hold only `infrastructure/` code and `app/entrypoints/` does not exist yet; details in
`.agents/rules/backend.md`.

## Terraform and deploy

- CI never applies Terraform: `terraform/` only goes through fmt, validate, TFLint and
  Checkov, and no workflow runs `terraform plan` or `apply`. Editing it changes no stand.
- Staging runs on the course VPS, outside Terraform (`docs/INFRASTRUCTURE.md` §8).
- Hetzner + Terraform is a working alternative: only an operator applies it, by hand
  (`docs/INFRASTRUCTURE.md` §3). With `STAGING_HOST` set, CI deploys the app to that
  existing host; it still creates no infrastructure.
- Deploys run on scripts: `deploy/scripts/`, through the `deploy-staging` job in
  `.github/workflows/ci-cd.yml`.

## Context discipline

- Never read a `docs/*.md` over 80 KB whole: `docs/READING_MAP.md`, then
  `grep -n '^## ' <file>`, then only that section by line range (offset/limit or `sed -n`).
- A survey of more than one file or folder goes to a sub-agent (`.agents/README.md` §
  Sub-agents across harnesses); only a summary comes back. A skill that forbids sub-agents
  wins for its own steps.
- One task type per session (implementation, review, acceptance); on a switch, a short
  handoff and a new session.
- Screenshots only for visual acceptance criteria.

## Conventions

- Branches: `feat/<slug>`, `fix/<slug>`, `docs/<slug>`, `chore/<slug>` (also for
  `refactor`/`test`/`ci`/`perf`/`style` work), `deps-update-YYYY-MM-DD`, slug
  preferably `<issue>-<kebab-case>`.
- Commits: Conventional Commits, reference the issue (`(#N)` in the subject
  or `Refs #N` in the footer; `Refs owner/repo#N` for another repo's issue).
- PR title: conventional, ≤72 characters.
- PR body: `What` / `Why` / `How to verify` / `Refs`, in that order.
- One approving review on the current head and all review threads resolved are required
  before merge; a push that changes the PR diff dismisses the approve.
- Rebase on `main` before requesting review and again before merge (branch up to date).
- No closing keyword and no Development-panel link: the tech lead closes the issue after
  checking its AC (`docs/CONTRIBUTING.md`).

## Where the details live

- `.agents/README.md` — layout, harness matrix, sync map.
- `.agents/rules/` — stack and git-workflow rules.
- `.agents/skills/` — agent skills (agent-loop, code-review, tdd,
  pull-request, planning-and-task-breakdown, qa, e2e-test, create-issue,
  issue-graph, implement-issue, accept-issue, pr-review).
- `.agents/agents/` — agent definitions.
- `.agents/templates/` — code/test templates with proof blocks.
- `docs/BACKEND_ARCHITECTURE.md` — Clean Architecture layout in full.
- `docs/ARCHITECTURE.md` — one-page overview of the current pipeline from webhook to published review.
- `docs/SYSTEM_DESIGN.md` — product architecture (this repo, `main`).
- `docs/READING_MAP.md` — which section of the three large specs to open for a task.
- [docs/TEST_PLAN.md](docs/TEST_PLAN.md) — canonical API/UI test strategy and benchmark methodology.
- `docs/MONITORING.md` — monitoring stack (Prometheus, Grafana, Alertmanager), alerts and their roles.
- `docs/WORKER_SHUTDOWN.md` — worker graceful shutdown deadlines, delivery resilience, and lease recovery.
- `review/` — the AI reviewer product's own prompts and rule sets, not covered here.
- `CLAUDE.md` only imports this file — edit `AGENTS.md`.

## What NOT to do

- Do not add a dependency without a line in the PR body.
- Do not let a repository call `commit()` — only the use case commits;
  repositories only `flush()`.
  Narrow exception: `SqlAlchemyUsageLedger.record` writes `usage_events` in its own
  short transaction after the provider call completes, so cost survives rollback of
  the main run. Second narrow exception (ADR 0002 §3.3, #371):
  `SqlAlchemyBillingLedgerStore.record_call_debit` and
  `SqlAlchemyBillingLedgerStore.settle_run` write only a run's charge rows, their
  reversals and the refunds at the run's final result (`credit_ledger`) and the
  release of its hold, in their own short transaction right after `usage_events`,
  after the run's final state is committed, or later from the leader catch-up job,
  idempotently; the rows, keys and hold mechanics are defined in #371. The hold
  written at claim (gate 1), raised or released at gate 2, recalculated on engine
  fallback, and released when `billing_enforcement` is turned off is written by an
  ordinary use case (claim, gate 2, engine fallback, flag turn-off) in that use
  case's own transaction through a `billing` port; grant expiry is also written by an
  ordinary use case (one transaction per workspace). Neither is part of this
  exception. These exceptions do not apply to ordinary repositories and do not permit
  network calls inside a DB transaction (.agents/rules/backend.md §3.3).
  <!-- SYNC: the same exception in AGENTS.md, .agents/rules/backend.md §3 item 3 (authoritative), docs/BACKEND_ARCHITECTURE.md (UnitOfWork) and ADR 0002 §3.3; change all four together -->
- Do not put business logic in a router — decode the transport contract and
  call a use case.
- Do not skip the gates or claim done with gate errors or new warnings (`uv run ruff check .`,
  `uv run ruff format --check .`, `uv run mypy .`, `uv run pytest`, criteria in
  `.agents/rules/backend.md` §4).
