# Backend rules

## 1. Non-negotiables

- Always use uv for dependencies and running tools (never pip/poetry).
- Never `--no-verify`.
- Run the gates before claiming done without errors or new warnings: `uv run ruff check .`,
  `uv run ruff format --check .`, `uv run mypy .`, `uv run pytest` (criteria for
  zero warnings and `ruff` rule rationale: see §4).
- No new dependency without a line in the PR body (`uv add`, commit `uv.lock`).
- Never edit files owned by another open PR without a comment there.
- User docs (the UI repo `docs-site/content/docs/`) follow `docs/CONTRIBUTING.md` §8: a PR that
  changes user-visible behavior links a UI PR or issue; the core pages change only with an
  explicit review.

## 2. Commands

<!-- SYNC: commands table mirrored in AGENTS.md § Commands — change both together -->

| Task           | Command                                            | Source          |
| -------------- | --------------------------------------------------- | ---------------- |
| Env setup      | `cp .env.example .env`                             | main             |
| Install        | `uv sync`                                          | main             |
| Dev server     | `uv run uvicorn app.main:app --reload`             | main             |
| Lint           | `uv run ruff check .`                              | main             |
| Format         | `uv run ruff format .`                             | main             |
| Format check   | `uv run ruff format --check .`                     | main             |
| Typecheck      | `uv run mypy .`                                    | main             |
| Test           | `uv run pytest`                                    | main             |
| Local infra    | `docker compose up -d`                             | main             |
| Migrate        | `uv run alembic upgrade head`                      | main             |
| New migration  | `uv run alembic revision --autogenerate -m "…"`    | main             |

`uv.lock` is committed; `requires-python = "==3.13.*"`. Pre-commit checks the
root layout: generic hooks cover repository files, Ruff lint covers `app/`,
`tests/` and `alembic/`, Ruff format and mypy cover `app/` and `tests/`.
Migrations are frozen, so they are not reformatted by a hook. Run the commands
above directly before claiming done as the final gates.

## 3. Layout & boundaries

All of this section describes the target layout of `docs/BACKEND_ARCHITECTURE.md`;
on `main` today `app/` holds `bootstrap/`, `common/` and the modules' `infrastructure/` code.

Clean Architecture, module-first: `app/bootstrap/`, `app/common/{application,domain,
infrastructure}`, `app/modules/<m>/{domain,application,infrastructure}`,
`app/entrypoints/{api,webhook,worker,…}`.

1. Dependency rule: `entrypoints → application → domain`, `infrastructure →
   application/domain` — never the other way round.
2. Ports (interfaces) live in the module that consumes them, not the module that
   implements them.
3. `UnitOfWork`: repositories call `flush`, never `commit` — the use case commits.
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
   network calls inside a DB transaction.
   <!-- SYNC: the same exception in AGENTS.md, .agents/rules/backend.md §3 item 3 (authoritative), docs/BACKEND_ARCHITECTURE.md (UnitOfWork) and ADR 0002 §3.3; change all four together -->
4. No DB transaction spans an LLM or GitHub call; network calls happen outside the
   transaction boundary.
5. Alembic revisions are frozen: a merged revision is never edited, not even by a
   formatter or an import sorter — changes go into a new revision. Explicit
   `op.create_table` and friends, never `Base.metadata.create_all/drop_all`;
   revision ids are `YYYYMMDD_NNNN`.
6. `StrEnum` maps to a PostgreSQL native `ENUM` type.
7. CHECK constraints and indexes (partial unique ones included) get hand-written
   `ck_/ix_/uq_<table>_…` names. There is no `MetaData` naming convention, so PK,
   FK and most unique constraints keep PostgreSQL's default names; introducing a
   convention is a decision of its own (it would re-prefix the existing `ck_` names).

All adapters, authorization helpers and factories accepting `scope: AuthScope | None` must
fail closed: construction or invocation raises `ValueError` without `AuthScope` unless a
trusted internal caller explicitly passes `allow_unscoped=True`. Current adapter examples are
[`SqlAlchemyRunRepository`](../../app/modules/reviews/infrastructure/run_repository.py),
[`SqlAlchemyCancelRunUnitOfWork`](../../app/modules/reviews/infrastructure/run_repository.py),
[`SqlAlchemyRerunStore`](../../app/modules/reviews/infrastructure/rerun_store.py),
[`SqlAlchemyRerunUnitOfWork`](../../app/modules/reviews/infrastructure/rerun_store.py),
[`SqlAlchemyPullRequestQueries`](../../app/modules/reviews/infrastructure/pull_request_queries.py),
[`SqlAlchemyRepositorySettingsStore`](../../app/modules/repositories/infrastructure/repository_settings.py),
and [`SqlAlchemyRepositorySettingsUnitOfWork`](../../app/modules/repositories/infrastructure/repository_settings.py).
The authorization helper
[`authorized_run`](../../app/modules/reviews/infrastructure/run_repository.py) checks scope
directly; the factory [`ReviewsApiResources.run_repository`](../../app/bootstrap/reviews_api.py)
delegates to the protected repository constructor. Never infer permission to bypass scope
from a missing scope.

## 4. Language rules

- Python 3.13 (`requires-python = "==3.13.*"`); full type annotations are mandatory
  (mypy `strict`). Every module starts with `from __future__ import annotations`
  (forward references; matches the api #4 models).
- SQLAlchemy 2 typed models: `Mapped[...]` / `mapped_column`, no SQLModel.
- FastAPI endpoints are `async def`.
- Pydantic DTOs sit at the boundary; wire payloads use camelCase aliases
  (`alias_generator=to_camel` — pending role 6 decision).
- No bare `except`; never silently swallow an error.
- No business logic in routers — routers decode the transport contract and call a
  use case.
- Enums are `StrEnum`.
- Ruff: `select = ["E", "F", "I", "UP", "B", "SIM", "W", "FA", "G", "PIE", "T10", "TID", "PLE", "YTT", "ANN", "D", "S608"]`,
  line length 100, `[tool.ruff.lint.pydocstyle] convention = "google"`,
  `ignore` in `pyproject.toml` (no package-wide `# noqa`, no directory `per-file-ignores` but one:
  `S608` in `scripts/` and `tests/`, where no request reaches the SQL, and in the eval corpus
  `test-prs-dataset/`).
  - `S608` (SQL built from strings) stands in for the SQL injection rules of Skylos, which
    `[tool.skylos]` turns off as false positives on SQLAlchemy Core (#263). It sees only `SELECT`,
    `INSERT`, `UPDATE` and `DELETE`: DDL, `SET` or `LISTEN` built from strings is for the reviewer
    to check.
  - Baseline census at merge-base `8f7d3046` (`ruff 0.16.6`, entire repository `.` including
    `.agents/`):
    - Clean expanded families (0 hits at `8f7d3046`): `W`, `FA`, `G`, `T10`, `TID`, `PLE`, `YTT`.
      `PIE` had 5 `PIE810` hits at `8f7d3046`; all 5 are fixed in this PR, so all selected families
      (outside the explicit `ignore` list in `pyproject.toml`) have **0 hits** after PR #594.
    - `D` (13,943 total hits at `8f7d3046`):
      - Presence rules `D100`–`D107` (12,564 hits: 7,865 `D103`, 2,645 `D102`, 1,240 `D101`,
        557 `D107`, 190 `D105`, 41 `D100`, 26 `D104`) omitted to avoid boilerplate on helpers/tests.
      - `D401` (649 hits; repository docstring style favors descriptive noun phrases/summaries
        over imperative mood) disabled by `convention = "google"` alongside `D203`/`D213`.
      - Formatting backlog (730 hits, including 332 inside `.agents/` SYNC copies from UI):
        `D205` (365 hits: 203 outside, 162 in `.agents/`), `D209` (327 hits: 168 outside, 159 in
        `.agents/`), `D301` (16 hits: 15 outside, 1 in `.agents/`), `D403` (13 hits: 3 outside,
        10 in `.agents/`), `D202` (8 hits: 4 in `app/`, 4 in `tests/`),
        `D210` (1 hit in `.agents/`).
      - All other Google-convention rules (`D200`, `D201`, `D206`–`D208`, `D211`, `D212`,
        `D214`, `D300`, `D402`, `D405`, `D410`–`D412`, `D414`–`D419`) had 0 hits and are strictly
        enforced.
    - `ANN` (738 total hits at `8f7d3046`): `ANN401` (731 `Any` usages: 29 `app/`, 561 `tests/`,
      17 `scripts/`, 2 `review/`, 122 `.agents/`) ignored because explicit `Any` is pervasive across
      dynamic payloads, test fakes, fixtures, and mocks; mypy strict mode does not enforce
      `disallow_any_explicit`, so explicit `Any` is not checked by gates; the remaining 7 hits in
      `tests/` were typed directly in this PR.
    - Deferred families (not yet in `select`):
      - `ERA001` (1 hit at `8f7d3046`, inside `.agents/` SYNC copy; the 2 hits in `tests/`
        were already resolved on `main` in #458 Part 1).
      - `RUF` (401 homoglyph hits at `8f7d3046`: 366 `RUF001`, 18 `RUF002`, 17 `RUF003`; deferred
        because Cyrillic letters in Russian test fixtures/requirements alongside en-dashes trigger
        false positives).
- Zero warnings (gate pass criteria; policy expectation of clean code):
  - `uv run ruff check .`: exit code `0`, `All checks passed!`, 0 configuration warnings.
  - `uv run ruff format --check .`: exit code `0`, all files formatted, 0 warnings.
  - `uv run mypy .` (on Linux; `uv run mypy --platform linux .` on macOS/Windows): exit code `0`,
    `Success: no issues found in <N> source files` (`strict = true` on `app/` and `tests/`),
    0 warnings/errors.
  - Local test run `uv run pytest`: exit code `0`, 0 failed; `-m integration` tests are skipped
    when `TEST_DATABASE_URL` / `TEST_RABBITMQ_URL` are unset; platform skips are acceptable;
    policy expectation of 0 new warnings emitted by repository code.
  - CI test step `Unit tests (zero skips)` in `ci-cd.yml` (`uv run pytest -m "not integration"`
    `-n auto -rs --strict-markers ...`): exit code `0`, 0 skipped; policy expectation of
    0 warnings from repository code (`app/`, `tests/`, `scripts/`, `review/`).
    The external warning baseline consists of 2 external warnings emitted on testclient import
    (`StarletteDeprecationWarning` in `fastapi.testclient` and `DeprecationWarning` for
    `anyio.abc.BlockingPortal` in `starlette.testclient`); CI enforces fail-on-warning strictly
    for `CoverageWarning`.

## 5. Testing

- One feature per file prefix: `tests/test_<feature>.py`, or several
  `tests/test_<feature>_<aspect>.py` files sharing one prefix; PostgreSQL tests usually sit in
  `_postgres` files, as in the `test_clean_without_text_*` and `test_coverage_none_*` families.
- A test file over ~60 KB (bytes: `wc -c`, `git ls-tree -l`) is split by behavior into
  `tests/test_<feature>_<aspect>.py` files at its next edit. The split is a move-only commit
  before the behavior change: `pytest --collect-only -q` collects as many tests as before, and
  the docs that cite the old file (`git grep -n '<old name>' -- docs`) follow in that commit.
  A file owned by another open PR waits for its merge or a comment there (`AGENTS.md`).
- Plain `pytest`, no `pytest-asyncio` plugin — drive async code with `asyncio.run`.
- Unit tests exercise use cases against fakes of the ports (Protocols), not real
  infrastructure.
- Fakes, factories, DB setup and DB fixtures that two test files need live in one shared
  module of their topic: a non-`test_` module under `tests/`, as `tests/llm_fakes.py`,
  `tests/policy_snapshot_fakes.py`, `tests/trigger_uow.py` and `tests/portal_postgres.py`.
  They are imported, never copied into each file; a shared fixture reaches a test file
  through `pytest_plugins = ("tests.<topic>",)`. A loaded plugin is active for the whole
  run, so a shared module defines no autouse fixture. A shared module never imports from a
  `test_*.py` file and no file loads one as a plugin: a helper another file needs moves out
  of its test file first. Still not so — the ten files that load
  `tests.test_bitbucket_connections_postgres` as a plugin: those helpers move out at their
  next edit.
- Integration tests are marked `@pytest.mark.integration` (registered in
  `pyproject.toml`) and skip when `TEST_DATABASE_URL` is unset. The skip lives in the DB
  fixture: the shared fixture of the topic when files share one, a local fixture only when
  the file needs a setup of its own. A local fixture that only skips and enters the shared
  setup (the files that enter `portal_schema(...)` from a local fixture today) is a copy:
  it moves to a shared fixture of the topic at its file's next edit.
  `tests/conftest.py` holds only suite-wide fixtures (`_restore_logging`): no DB fixture
  and no DB setup. One exception: the `pytest.register_assert_rewrite` call, which keeps
  the asserts of a shared module rewritten. It takes a module that its test files import
  before pytest loads it as a plugin, or a plain module whose helpers assert (today
  `tests.worker_queue_postgres`, `tests.webhook_notifications_postgres`,
  `tests.rules_md_e2e`, `tests.deploy_host_fakes`, `tests.ci_workflow`,
  `tests.deploy_prod_workflow_fakes`, `tests.monitoring_deploy_host`,
  `tests.code_index_postgres`, `tests.portal_postgres`,
  `tests.code_index_indexer_support`, `tests.gitlab_projection_support`,
  `tests.telemetry_fakes`, `tests.github_webhook_fakes`,
  `tests.bitbucket_connection_postgres_support` and `tests.publish_run_review_fakes`).
- Assert literal values taken from the spec — never derive an expected value from
  the implementation under test.
- One test per behavior. Before adding a test, grep the feature's file prefix for the
  behavior: another input of a behavior already tested is a `pytest.mark.parametrize` row
  of literal values in that test, not a copy of it; a new test is for a new behavior.

## 6. Review focus

Order: `security → correctness → performance → readability`. What linters already
enforce (formatting, import order, unused vars, quotes, semicolons) is not review
material — leave it to the linters and the formatter.

## 7. References

- [README.md](../../README.md) — setup, run, lint/format/typecheck/test commands
  (this repo, `main`).
- `docs/BACKEND_ARCHITECTURE.md` — Clean Architecture layout in
  full.
- `docs/SYSTEM_DESIGN.md` — product architecture (this repo, `main`).
- `.agents/skills/` — skill catalog (frontmatter contract in `.agents/README.md`).
- `review/README.md` — the AI reviewer product's own
  prompts and rule sets, not covered by this file.
- `AGENTS.md` — cross-tool entry point (decided in [dmc-268-ui-t6#32](https://github.com/larchanka-training/dmc-268-ui-t6/issues/32)).
