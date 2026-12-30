# DMC-268 API (Team 6)

FastAPI backend with PostgreSQL.

## Setup

Requirements: [uv](https://docs.astral.sh/uv/) and Docker.

```bash
cp .env.example .env
uv sync
```

## Run

Docker, one step (full stack including the UI):

```bash
cp .env.example .env
docker compose up --build --wait
```

It starts PostgreSQL, RabbitMQ and Redis; then the one-shot `bootstrap` service applies the
migrations (`alembic upgrade head`), seeds the review prompts (`app.bootstrap.seed_prompts`), and
seeds local-only idempotent demo data (`app.bootstrap.seed_demo`, gated by
`DEMO_SEED_ENABLED=1`); `backend` and the review `worker` start only after it has completed, and
`ui` starts once `backend` is healthy.

The stack starts and becomes `healthy` with zero GitHub or LLM secrets: open
`http://localhost:8080/` for the UI HTML, and `GET http://localhost:8080/api/runs` without a token
returns the API's JSON `401` (`Bearer access token required`), not `index.html`. Without
`LLM_MODEL` / `LLM_API_KEYS`, review runs fail with `llm_unavailable`; without GitHub App OAuth
credentials (`GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `VITE_GITHUB_CLIENT_ID`) and `AUTH_JWT_*`
keys (see [Local auth keys](#local-auth-keys)), the sign-in button stays disabled or sign-in
answers `503`. Without `GITHUB_WEBHOOK_SECRET`, `POST http://localhost:8000/webhooks/github`
answers `503`; after setting a local secret in `.env` and re-running `docker compose up --wait`,
`uv run --env-file .env python scripts/webhook_smoke.py` exits `0`.

`ui` builds from `UI_BUILD_CONTEXT`, defaulting to the public UI repository
(`https://github.com/larchanka-training/dmc-268-ui-t6.git#main`, avoiding GHCR login and
staging-baked App values); set `UI_BUILD_CONTEXT=../dmc-268-ui-t6` in `.env` to build a local UI
checkout. `ui`, `rabbitmq` and `redis` bind `127.0.0.1` by default, while `backend` and `postgres`
bind `${BACKEND_PORT:-8000}:8000` and `${POSTGRES_PORT:-5432}:5432` (set
`POSTGRES_PORT=127.0.0.1:5432` to restrict Postgres to loopback).

To reset local state including seeded demo data, run `docker compose down -v`. Set
`DEMO_SEED_GITHUB_USER_ID=<your-github-user-id>` (present in `.env.example`) to also grant your
logged-in user access to the demo workspace and repositories in the UI/API (GitHub OAuth sign-in
replaces user grants from GitHub, so re-run `DEMO_SEED_GITHUB_USER_ID=<id> docker compose run --rm
bootstrap` after signing in if you want demo visibility restored). `--wait` returns when every
service is healthy. If a
migration fails, the command fails and new `backend` and `worker` containers are not started,
so a fresh stack without the schema never looks healthy. Containers that were already running
keep running: there the exit code of `up` is the only signal. `Can't locate revision` from
`bootstrap` means another branch has migrated the database further: go back to that branch or
reset with `docker compose down -v`. `immutable prompt changed` from `bootstrap` means that the
database holds another text for a prompt version `<key>.v<N>` from `review/prompts/`: a seeded
version never changes. If you edited that file, revert the edit and put the change into a new
version `<key>.v<N+1>.md` with `version: <N+1>` in its frontmatter (`bootstrap` activates the
newest version). If another branch seeded its own `<key>.v<N>`, reverting does not help: go back
to that branch. In both cases a reset with `docker compose down -v` also works.

Run the same command after pulling new commits: `--build` rebuilds the image and `bootstrap`
applies the new migrations. Without code changes `docker compose up --wait` is enough and,
unlike `--build`, needs no access to the registry.

| Service | What it runs | From the host |
|---|---|---|
| `ui` | dashboard (nginx, proxies `/api/*` to `backend:8000`) | `http://localhost:8080` (`127.0.0.1`) |
| `backend` | API, `uvicorn app.main:app` | `http://localhost:8000`, `http://localhost:8000/healthcheck` |
| `worker` | review worker, `python -m app.worker`: consumes the review queues | — |
| `bootstrap` | migrations, prompt seed, local demo seed, exits when done | — |
| `postgres` | PostgreSQL 17 | `localhost:5432`, user, password and database `app` |
| `rabbitmq` | RabbitMQ 4, the review queue broker | `localhost:5672`, management UI `http://localhost:15672`, `app` / `app` |
| `redis` | Redis 8, cache | `localhost:6379` |
| `webhook-worker` | only with `--profile webhooks` ([below](#webhook-worker)) | — |

`/healthcheck` is liveness only: it answers `200` without reading the database. Schema
readiness comes from the start order, not from an endpoint
([docs/BACKEND_ARCHITECTURE.md](docs/BACKEND_ARCHITECTURE.md#readiness-готовность-схемы)).

Stop:

```bash
docker compose down
docker compose down -v  # also remove the PostgreSQL, RabbitMQ and Redis volumes
```

Run the processes outside Compose (`uv run` does not read `.env` by itself; change the
`postgres` and `rabbitmq` hosts in `DATABASE_URL` and `RABBITMQ_URL` to `localhost`). Nothing
applies the migrations for you here:

```bash
docker compose up -d --wait postgres rabbitmq
uv run --env-file .env alembic upgrade head
uv run --env-file .env python -m app.bootstrap.seed_prompts
uv run --env-file .env uvicorn app.main:app --reload
uv run --env-file .env python -m app.worker  # review worker, in its own terminal
```

## Seed review prompts

`docker compose up` (plus local demo data) and the staging deploy (migrations and prompts only) do this in the `bootstrap` service. Outside Compose,
before running an application version that uses AI review, load the versioned
prompt artifacts into PostgreSQL from the repository checkout:

```bash
uv run python -m app.bootstrap.seed_prompts
```

The command requires `DATABASE_URL`. It is safe to run repeatedly; an existing
prompt version whose file content has changed causes the command to fail.

## Webhook, webhook-worker and local auth

### Local auth keys

Sign-in issues an RS256 access JWT signed with `AUTH_JWT_PRIVATE_KEY` and verified with
`AUTH_JWT_PUBLIC_KEY`. Generate a local pair once:

```bash
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out jwt.pem
openssl rsa -in jwt.pem -pubout -out jwt.pub
```

Copy both PEMs into `.env` as real multi-line values in single quotes (the code does not
convert `\n` escapes), then delete `jwt.pem` and `jwt.pub`. Docker Compose and
`uv run --env-file .env` both read this form:

```dotenv
AUTH_JWT_PRIVATE_KEY='-----BEGIN PRIVATE KEY-----
replace-with-the-jwt.pem-body
-----END PRIVATE KEY-----'
AUTH_JWT_PUBLIC_KEY='-----BEGIN PUBLIC KEY-----
replace-with-the-jwt.pub-body
-----END PUBLIC KEY-----'
```

`AUTH_JWT_ISSUER` and `AUTH_JWT_AUDIENCE` default to `dmc-268-api` and `dmc-268-ui`
(`docker-compose.yml`). GitHub sign-in also needs `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET`
of a dev GitHub App. Without the client ID, client secret, private key, issuer or audience
sign-in answers `503`; without `AUTH_JWT_PUBLIC_KEY` every authenticated endpoint does. Staging values and key rotation:
[docs/SECRETS.md](docs/SECRETS.md).

### Webhook

`POST /webhooks/github` checks the `X-Hub-Signature-256` HMAC with `GITHUB_WEBHOOK_SECRET` from
`.env` (empty → `503`, bad signature → `401`), stores the delivery in `webhook_events` and answers
`202` with `{"status": "pending"}`, or `"duplicate"` for a repeated `X-GitHub-Delivery`. Nothing
else happens in the request: webhook-worker projects the delivery later.

Start the stack (`bootstrap` applies the migrations before `backend` starts), then smoke-test the
endpoint:

```bash
docker compose up --build --wait
uv run --env-file .env python scripts/webhook_smoke.py
```

The script signs test deliveries with `GITHUB_WEBHOOK_SECRET` from the environment and checks
`202 pending` → `202 duplicate` → `401` for a bad signature against `--url` (default
`http://localhost:8000/webhooks/github`); `--count N` also prints p50/p95 latency. CI runs the
same script against the built image (job `Webhook container smoke`). Stop webhook-worker during
the smoke (`docker compose stop webhook-worker`; it runs only with `--profile webhooks`) or expect
failed projections: the test deliveries name installation 17 and repository 101, so the worker's
GitHub calls fail and it marks each delivery failed after three tries. To turn the same delivery
into a queued Run locally, follow the recipe in
[docs/WEBHOOK_WORKER.md](docs/WEBHOOK_WORKER.md#github-local-recipe-a-signed-labeled-delivery-creates-a-queued-run).

`POST /webhooks/gitlab/{installationId}` receives merge request events for one installed GitLab
connection. It is off by default: the API needs `GITLAB_WEBHOOK_INTAKE_ENABLED=true` (otherwise
every request gets `503`) and the connection needs `gitlab_admin activate`. `X-Gitlab-Token` is
checked first, against the stored digest of that connection's webhook secret: a wrong token, an
unknown or revoked connection get `401`, and a valid token for a connection that has not been
activated yet (`intake_enabled` is false) gets `503`; a `webhook-id` or `Idempotency-Key` header is required (`400` without it or
on a malformed request) and the body is limited to 10 MiB (`413`). An accepted delivery is stored
in `webhook_events` and answered `202` with `{"status": "pending"}`, or `"duplicate"` for a
repeated delivery key; webhook-worker projects it later. Connection setup (keyring, `gitlab_admin`
`create`, `bind-project` and `activate`, the project hook): [docs/SECRETS.md](docs/SECRETS.md).

### webhook-worker

webhook-worker projects installation and pull request events from stored deliveries. It wakes on
`NOTIFY webhook_work_available` after a new delivery, an OAuth reactivation of deferred ones or
a rules status request commits, with a 30 s fallback scan ([how it handles
deliveries](docs/WEBHOOK_WORKER.md#how-the-worker-handles-deliveries)). Label, push and CI
deliveries create Runs and publish them to the review queue, so it needs RabbitMQ: without
`RABBITMQ_URL` it does not start (the compose file passes it), and
without an active `review.system` prompt (`python -m app.bootstrap.seed_prompts`) no Run is
created. It runs in the `webhooks` profile and needs `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`
(multi-line PEM, quoted as above) and `GITHUB_APP_BOT_LOGIN` in `.env`, plus optional
`GITHUB_API_URL`:

```bash
docker compose --profile webhooks up -d webhook-worker
```

Details: [docs/WEBHOOK_WORKER.md](docs/WEBHOOK_WORKER.md).

### Local dev App

Local work uses the dev GitHub App `dmc268-t6-reviewer-dev`, not the staging App. Its values come
from the App's settings page, which only its owner (`axyi`) can open; ask the owner for them and
keep them in `.env` only: the App ID (`GITHUB_APP_ID`), a private key generated there
(`GITHUB_APP_PRIVATE_KEY`, multi-line PEM quoted as above), the webhook secret set on the App
(`GITHUB_WEBHOOK_SECRET`), and the client ID and a client secret (`GITHUB_CLIENT_ID`,
`GITHUB_CLIENT_SECRET`). `GITHUB_APP_BOT_LOGIN` is the bot login `<app-slug>[bot]`, here
`dmc268-t6-reviewer-dev[bot]`: empty, webhook-worker does not start; with the staging App's
login it does not skip the dev bot's own label events (Р-9, SD §8.3 in
[docs/SYSTEM_DESIGN.md](docs/SYSTEM_DESIGN.md)).

GitHub cannot reach `localhost`, so the dev App's webhook URL is a smee.io channel; its address
comes from the owner with the other values and is not kept in the repository. Run the API on
port 8000 (`uv run` reads `.env` only with `--env-file .env`) and, in a second terminal,
forward the channel to the webhook route with `smee-client` (needs Node.js for `npx`):

```bash
# terminal 1
uv run --env-file .env uvicorn app.main:app --reload
# terminal 2
npx smee-client --url "<smee channel URL>" --target http://localhost:8000/webhooks/github
```

The API stores each delivery and webhook-worker (above) projects it. The dev App is installed
(installation `172685946`) on the sandbox repository `axyi/dmc268-t6-sandbox-dev`: events of its
pull requests, such as the `ai-review` label, arrive along this path. Under GitHub App settings
(**Permissions & events -> Subscribe to events**), enable the active events: `pull_request`, `push`
(rules status refresh and RAG index updates on default-branch commits), `check_suite`,
`workflow_run`, `status`, `installation`, `installation_repositories`, and `repository` (canonical
table and permissions: [docs/SYSTEM_DESIGN.md](docs/SYSTEM_DESIGN.md#82-github-события-и-права)).

## LLM gateway

The review worker (`python -m app.worker`) builds the gateway once per process from `LLM_*`
and binds the models to each claimed attempt. Without `LLM_MODEL` it starts with a warning and
every run fails with `llm_unavailable`. That code is retryable, so a run takes all three
attempts (30 s and 2 min apart) before it ends `failed`; the message that names the missing
configuration is in `runs.error_message` only after the third one.

The review model is called through the LLM gateway (#33): one OpenAI-compatible adapter for
EUrouter and self-hosted servers, key rotation, retries, a fallback model, the run cost limit
and the attempt deadline of `docs/PIPELINE_SPEC.md` §3–§6. Configuration is `LLM_*` in
`.env` ([docs/SECRETS.md](docs/SECRETS.md)).

**Case → `ReviewOutput` + usage, without a database** — the entry point of eval #30 (live mode):

```python
from app.bootstrap.llm_gateway import ReviewCase, review_case
from app.modules.reviews.infrastructure.llm.settings import LlmSettings

result = await review_case(
    ReviewCase(diff=unified_diff, system=prompt_text, pr_meta=pr_meta),
    LlmSettings.from_env(os.environ),
)
result.output   # ReviewOutput (typed, schema- and Pydantic-checked)
result.usage    # one LlmUsage per provider call: provider, actual model, tokens, cost_usd
result.calls    # the llm.call records: kind (primary/retry/repair/fallback), model, duration
```

A failure raises `ReviewCaseFailed` — an `LlmCallFailed` with `error_code` (`llm_timeout`,
`llm_rate_limited`, `llm_unavailable`, `llm_payment_required`, `llm_invalid_output`,
`llm_context_overflow`, `budget_exceeded`, `deadline_exceeded`), `usage` and `trace`
(every call with its error).
Usage and the trace live in memory; `transport=` accepts a fake.

Manual live run (needs `LLM_MODEL` and `LLM_API_KEYS`; not part of the required CI) — prints
provider, model, every call (with its error), tokens, cost and latency as JSON; exit 1 when the
gateway failed, 2 on a configuration error. `uv run` does not read `.env` by itself:

```bash
uv run --env-file .env python -m app.bootstrap.llm_gateway review/examples/sample.diff
uv run --env-file .env python -m app.bootstrap.llm_gateway --task conventions review/examples/sample.diff
```

The default task validates `ReviewOutput`; `--task conventions` validates
`RepoConventionsDraft`. On EUrouter, dispatch the manual `LLM live run` workflow
(`.github/workflows/llm-live-run.yml`, Actions → Run workflow) with the primary model,
fallback model and diff. It runs four checks: primary review with fallback, fallback
review alone, primary conventions with fallback, and fallback conventions alone. The
workflow uses the organization secret `AI_DMC268_T6` and writes a per-step summary.
Strict D7 is confirmed for a step only when its response validates and the trace is
exactly `calls == [primary]`; repair, retry or fallback is reported separately.

For a self-hosted model in dev (LM Studio, Ollama, vLLM): `LLM_BASE_URL=http://localhost:1234/v1`,
`LLM_MODEL=<model>`, `LLM_CONTEXT_WINDOW=<tokens>` and, if the server has no strict JSON Schema
mode, `LLM_STRUCTURED_OUTPUT=prompt_json` with `LLM_ALLOW_PROMPT_JSON=1`. Two limits of local
models: a call has a fixed 90 s timeout for fast (`GatewayPolicy.call_timeout_s`, not set from
env), which reasoning models on local hardware usually exceed; and LM Studio with gpt-oss
answers HTTP 400 to the strict schema (`json_schema`), so it needs the two `prompt_json`
settings above.

## Tests

```bash
uv run pytest
```

Integration tests (`-m integration`) need a real PostgreSQL and RabbitMQ and are skipped without
the variables below. The local stack serves both:

```bash
docker compose up -d --wait postgres rabbitmq
docker compose exec rabbitmq rabbitmqctl add_vhost test
docker compose exec rabbitmq rabbitmqctl set_permissions -p test app '.*' '.*' '.*'

TEST_DATABASE_URL=postgresql+psycopg://app:app@localhost:5432/app \
TEST_RABBITMQ_URL=amqp://app:app@localhost:5672/test \
uv run pytest -m integration -rs
```

| Variable | Needed by | Notes |
|---|---|---|
| `TEST_DATABASE_URL` | every integration test | Most tests get a database of their own, a copy of a template that each pytest process migrates once (`tests/template_database.py`); the rest, the tests of the migrations among them, create a random schema in this database and migrate it. Each test drops only what it created, so the database of the local stack is safe to use. A run killed by SIGKILL or the OOM killer cannot: it leaves its `tmpl_*` and `test_*` databases. List them with `SELECT datname FROM pg_database WHERE datname LIKE 'tmpl\_%' OR datname LIKE 'test\_%'` and drop them by hand with `DROP DATABASE … WITH (FORCE)` once no other run uses the server. The user needs `CREATEDB` and `CREATE SCHEMA`. |
| `TEST_RABBITMQ_URL` | worker, index queue, rerun and cancel tests | The tests delete and redeclare the review and index topologies. Give them their own virtual host (`/test` above), never `/`, where the compose `worker` consumes. |

The tests outside `-m integration` need no services and run in parallel:
`uv run pytest -m "not integration" -n auto`. Do not use `-n` for integration tests: they share
advisory-lock keys, NOTIFY channels and RabbitMQ names, so parallel runs on one database or
virtual host interfere.

CI fails on a skipped test. Job `Python lint / type / unit` runs the tests outside
`-m integration` with `-n auto`, without service containers. The four `Python integration (k/4)`
jobs each run a quarter of the integration tests (`--splits 4 --group k`, pytest-split) with
their own PostgreSQL and RabbitMQ. The required check `Python lint / type / test` is green only
when all of these jobs succeeded and every collected integration test ran in exactly one shard.
pytest-split balances the shards by `.test_durations`. To create or refresh that file, download
the `test-durations` artifact of a green `main` run, unzip it into the repository root and commit
it ([CICD](docs/CICD.md#1-конвейер)).

## Lint & format

```bash
uv run ruff check .
uv run ruff format --check .
uv run ruff format .
```

## Type check

```bash
uv run mypy .
```

## Environments

Staging выкатывается автоматически при каждом push в `main` ([docs/CICD.md](docs/CICD.md)). Prod-адреса зарезервированы на edge-прокси и, пока prod не задеплоен, отвечают заглушкой `503`.

| Сервис | Staging | Prod |
|---|---|---|
| API | [staging-api.dmc268-t6.axyi.ru](https://staging-api.dmc268-t6.axyi.ru/healthcheck) · [Swagger](https://staging-api.dmc268-t6.axyi.ru/docs) | [api.dmc268-t6.axyi.ru](https://api.dmc268-t6.axyi.ru) |
| Webhook `POST /webhooks/github` | `https://staging-api.dmc268-t6.axyi.ru/webhooks/github` — обслуживает API; [staging-webhook.dmc268-t6.axyi.ru](https://staging-webhook.dmc268-t6.axyi.ru) зарезервирован под отдельный сервис и отвечает заглушкой `503` | [webhook.dmc268-t6.axyi.ru](https://webhook.dmc268-t6.axyi.ru) — зарезервирован |
| Лендинг (выкатывает [dmc-268-ui-t6](https://github.com/larchanka-training/dmc-268-ui-t6)) | [staging.dmc268-t6.axyi.ru](https://staging.dmc268-t6.axyi.ru) (и `staging-www.`) | [dmc268-t6.axyi.ru](https://dmc268-t6.axyi.ru) (и `www.`) пока показывает staging-лендинг, до первого выката лендинга — заглушка `503` |
| Документация пользователя (выкатывает [dmc-268-ui-t6](https://github.com/larchanka-training/dmc-268-ui-t6)) | [staging.dmc268-t6.axyi.ru/docs](https://staging.dmc268-t6.axyi.ru/docs) | [dmc268-t6.axyi.ru/docs](https://dmc268-t6.axyi.ru/docs) пока показывает staging-документацию, до первого выката — заглушка `503` |
| Web UI ([dmc-268-ui-t6](https://github.com/larchanka-training/dmc-268-ui-t6)) | [staging-ui.dmc268-t6.axyi.ru](https://staging-ui.dmc268-t6.axyi.ru) | [ui.dmc268-t6.axyi.ru](https://ui.dmc268-t6.axyi.ru) |

`https://dmc268-t6.axyi.ru` — публичный лендинг (пока staging-лендинг, до `landing-prod`); редиректа на prod UI больше нет. Браузер мог закэшировать старый постоянный редирект: проверять через `curl` или приватное окно.

## Установка

Prod App публичный: [ai-codereviewer-bot](https://github.com/apps/ai-codereviewer-bot). Владелец — организация `dmc-268`. Права, события и передача staging App — в [docs/GITHUB_APP.md](docs/GITHUB_APP.md).

Поставить App на репозиторий аккаунта, который им не владеет:

1. Открыть https://github.com/apps/ai-codereviewer-bot/installations/new от имени этого аккаунта и выбрать репозитории. Не ставить prod App туда, где уже стоит staging App `dmc268-t6-reviewer`.
2. GitHub присылает `installation.created` на `https://api.dmc268-t6.axyi.ru/webhooks/github`. Доставка видна владельцу App в Recent Deliveries. Пока установку не привязали, webhook-worker её не проецирует.
3. Войти на prod UI (`https://ui.dmc268-t6.axyi.ru`). Вход привязывает установку к Workspace ([docs/SECRETS.md](docs/SECRETS.md), «Регистрация и проверка»). До входа доставка остаётся `ignored_unknown_installation`, и лейбл не создаётся.
4. После проекции worker создаёт лейбл `ai-review` запросом `POST /repos/{owner}/{repo}/labels`. Ответ 422 значит, что лейбл уже есть.

### Снятие страницы

Чтобы страницу больше не предлагали чужим аккаунтам, owner организации `dmc-268` открывает настройки App и меняет «Where can this GitHub App be installed?» с Any account на Only on this account. Уже сделанные установки остаются, пока их не снимут в каждом аккаунте. App и секреты это не удаляет.

## Docs

| Документ | Содержание |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Цепочка от вебхука до опубликованного ревью: что работает в коде сейчас, одной страницей |
| [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) | Сценарий демо v1.0 на staging: 7–10 минут от PR с багами до аналитики, запасной путь |
| [docs/INFRASTRUCTURE.md](docs/INFRASTRUCTURE.md) | Курсовой VPS и DNS, архитектура Hetzner, Terraform (`api-staging` + `ui-staging`), удаление стенда |
| [docs/CICD.md](docs/CICD.md) | Пайплайн, deployment, rollback, цели выката и edge-прокси |
| [docs/DR_PLAN.md](docs/DR_PLAN.md) | План восстановления: сервисы, упавший сервис, стенд с нуля, fail open и fail closed по классам сбоев |
| [docs/SECRETS.md](docs/SECRETS.md) | Перечень secrets, доставка на staging, git и логи |
| [docs/GITHUB_APP.md](docs/GITHUB_APP.md) | Публичная страница GitHub App: владельцы, манифест, права |
| [docs/WEBHOOK_WORKER.md](docs/WEBHOOK_WORKER.md) | webhook-worker: запуск, проекция событий PR и лейбла `ai-review`, повторы квитанций |
| [docs/WORKER_SHUTDOWN.md](docs/WORKER_SHUTDOWN.md) | worker: graceful shutdown (35/40 с), доставка ревью/индекса, возврат lease и recovery |
| [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) | Процесс работы: роли, путь задачи, треды ревью, вердикты, споры, мерж; §10 — автору вне команды |

## Pre-commit

Install hooks:

```bash
uv run pre-commit install --config .pre-commit-config.yaml
```

Run manually:

```bash
uv run pre-commit run --config .pre-commit-config.yaml --all-files
```
