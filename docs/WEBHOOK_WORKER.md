# Provider webhook receipt worker

The GitHub endpoint verifies the signature; the default-off installed GitLab endpoint
verifies the selected connection's webhook-secret digest. Bitbucket Cloud verifies a
per-repository HMAC secret over the original body bytes. Each commits a durable JSONB
receipt before returning `202`. The worker claims provider-bound receipts and projects
GitHub installation/PR events, GitLab MR events or Bitbucket PR/push events after the HTTP
response. Expired claims and failed dispatches are retried. GitLab setup and external
activation gates are below.

Set `DATABASE_URL` and `RABBITMQ_URL` (both required). For GitHub replay, set
`GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, and `GITHUB_APP_BOT_LOGIN` together (the exact
App bot login, such as `example[bot]`), or omit all three. Partial App settings fail
startup. GitLab-only replay uses the complete optional runtime block in `.env.example`
and needs no GitHub App. With `REDIS_URL`, webhook and review workers share the async
GitHub installation-token cache (`token:{installation_id}`, expiry minus 60 seconds);
without Redis, or on Redis errors, tokens use a safe local in-memory fallback. This
cache does not grant GitLab credential authority.

For Bitbucket replay, `BITBUCKET_CREDENTIAL_KEYS` and `BITBUCKET_ACTIVE_KEY_ID`
must be a complete keyring in the webhook worker, review worker and API;
`BITBUCKET_WEBHOOK_BASE_URL` belongs only to the API. The provider token stays
encrypted in the database and is resolved only after the original binding and
generation are checked. See [SECRETS](SECRETS.md#bitbucket-cloud-333) and the
[signed receiver contract](BITBUCKET_WEBHOOK.md).

Apply the migrations and seed the prompts: without an active `review.system`
prompt no Run is created. Then run:

```bash
uv run alembic upgrade head
uv run python -m app.bootstrap.seed_prompts
uv run python -m app.webhook_worker
```

For local Docker Compose, set `GITHUB_WEBHOOK_SECRET`, `GITHUB_APP_ID`,
`GITHUB_APP_PRIVATE_KEY`, and `GITHUB_APP_BOT_LOGIN` in `.env` and start the `webhooks` profile
(the compose file passes `RABBITMQ_URL` itself): the one-shot `bootstrap` service applies the
migrations and seeds the prompts before `webhook-worker` starts. A worker started outside
Compose needs the same database and broker plus the provider configuration it serves.
Compose/deploy scripts do not provision the new GitLab runtime settings; use explicitly
protected process environment for an authorized GitLab setup (see SECRETS).
Values of the dev GitHub App and its smee.io delivery path: [README](../README.md#local-dev-app).

```bash
docker compose --profile webhooks up --build
```

## Bitbucket Cloud replay

The Bitbucket worker uses the same durable receipt claim/replay loop. Its
receiver stores signed `repo:push`, `pullrequest:created`, `pullrequest:updated`,
`pullrequest:fulfilled`, and `pullrequest:rejected` deliveries. A receipt can
project a current PR, be ignored when the event is irrelevant or its original
binding is inactive, or be deferred when a concurrent token rotation prevents
a safe provider read. `credential_rotated` and `canonical_stale` are deferred
reasons; `invalid_payload` and `identity_mismatch` are invalid-event reasons.
Projection refetches the current PR, and close events cancel active work. A
`repo:push` fan-out advances through bounded five-PR pages and resumes on the
saved receipt position; a shared provider pause fails visibly after six hours
from receipt arrival. See
[Bitbucket webhook](BITBUCKET_WEBHOOK.md) and [pipeline](PIPELINE_SPEC.md#bitbucket-cloud-path-333).

## Installed GitLab replay and activation

Supported GitLab compatibility starts at 17.4. The non-browser endpoint is
`POST /webhooks/gitlab/{installationId}`; installation UUID selects stored authority,
never authority from JSON. With admission enabled it verifies exactly one
`X-Gitlab-Token`, enforces the 10 MiB streaming/strict UTF-8 JSON limit and requires
`X-Gitlab-Event` plus stable `webhook-id` (fallback `Idempotency-Key`; both must agree).
Duplicate keys with different payload fail rather than create another event.
`X-Gitlab-Event-UUID`/`X-Gitlab-Webhook-UUID` alone are insufficient. Receipt keys are
namespaced by `gitlab` and original installation UUID. No provider request occurs in
the receiver, and unsupported valid events receive a durable ignored outcome.

HTTP admission defaults off (503) and is independently controlled by API
`GITLAB_WEBHOOK_INTAKE_ENABLED`; only empty/true/false are accepted after trim/case
normalization. API admission needs DB plus digest, no decryption keyring. Replay and
review require all three `GITLAB_CREDENTIAL_KEYS`, `GITLAB_ACTIVE_KEY_ID`,
`GITLAB_ALLOWED_ORIGINS`; optional exact `GITLAB_PRIVATE_ORIGINS` and verified
`SSL_CERT_FILE` trust are described in [SECRETS](SECRETS.md). A nonempty private value
alone, including `[]`, triggers partial-config failure; SSL_CERT_FILE alone and legacy
process PAT/base URL do not enable runtime. No process PAT/base fallback is used.

Use the supported `uv run python -m app.gitlab_admin` create/bind/inspect/rotate/revoke/
activate commands in SECRETS. Do not seed GitLab by copying the GitHub SQL below.
Create/bind leave intake disabled. Activate requires `--expected-generation`, stored
credential reauthentication, all binding identities/API access, active prompt and at
least one enabled/available rule-ready `wait_for_ci=never` repository; it has no budget
gate. Rotation and revoke retire active work under the immutable origin, even after
ownership changed. Recovery inspect/revoke use DB only when keys are unavailable.

Replay uses the shared receipt engine: provider-local claims with five-minute leases,
240-second dispatch timeout, bounded failure retries (30 seconds, three attempts),
30-day finished receipt retention and commit-before-ack/outbox publication. GitLab and
GitHub stores never claim or purge each other's rows. A scheduler round gives each
configured provider one bounded batch of up to 100; only a full error-free batch asks
for immediate continuation. A scan failure or a batch with errors cools down that
provider for the poll interval (30 seconds); wake hints cannot bypass the cooldown or
starve the other provider. The shared wake event is cleared once before the round so
hints during either dispatch survive. Purge runs per provider on startup/hourly;
installation revival, OAuth wake semantics, CI and removal markers remain GitHub-only.
GitLab connection readiness is not supplied by GitHub OAuth reconciliation.

MR open/update/reopen fetch current state under the MR projection lock, then apply
bound target identity and `wait_for_ci=never` eligibility before enqueue. Close/merge
and changed heads cancel old work. GitLab creates no GitHub check-run, consumes no
GitHub CI/no-CI sweep and offers fast analysis only. Review worker uses real mandatory
policy/context and installed publication resources; docs/PIPELINE_SPEC.md §8.4 describes
the immutable fork/diff/blob/tree boundaries. Networks remain outside SQL transactions.

#171 is included through merge 05a96bc4 and rebase onto main 063496ec.
Real activation/live acceptance still requires current integration review, explicit
selective authorization and real MR/run/discussion/redelivery evidence. Synthetic component proof does not satisfy that gate. The final
local stand attempt recorded 27 passed and one failed assertion. Trust, tree/policy
revision and incomplete-source groups passed, including verified-TLS CLI activation,
target/start 75/25 language sizes and incomplete-source rejection before model/cache.
The GitLab-only worker group stopped at durable receipt replay with
`CanonicalMergeRequestInvalidResponse`; the specific cause remains unresolved. The
configured-GitHub/retry/redelivery, retirement/sibling and generation-two groups were
unreached. No model or publication traffic occurred, so nonempty inline/summary and
confirmed redelivery remain unproved. These were prepared-receipt checks against local
stand-ins, not HTTP webhook ingress or live acceptance. The default-off flag is not an
operator bypass of the live acceptance gate.

## GitHub local recipe: a signed `labeled` delivery creates a queued Run

`scripts/webhook_smoke.py` alone only checks that the API accepts a delivery (202). It sends
installation 17 and repository 101: against the real GitHub the worker's calls fail (GitHub does
not know installation 17), so the delivery is marked failed after three tries and no Run is
created; with the stub below but without the seed it is deferred with
`ignored_unknown_repository`. To get a Run, seed that installation and repository and point the
worker at `scripts/github_stub.py`, which answers the installation token and PR 7 with the
`ai-review` label. Start from a clean database with only PostgreSQL and RabbitMQ up: the
compose `backend` would hold port 8000, the compose `worker` would take the Run from the
queue, and the compose `webhook-worker` could claim the delivery against the real GitHub. The
SQL seed (the `psql` block of `INSERT`s below) fails on a second run, unlike `seed_prompts`,
which is safe to rerun; to repeat the recipe, start again from `down -v`, which deletes the
local database and broker volumes:

```bash
docker compose --profile webhooks down -v
docker compose up -d --wait postgres rabbitmq
```

One-time setup of that database, from the repository root:

```bash
# .env.local: the API and the worker read the same values
cat > .env.local <<'ENV'
DATABASE_URL=postgresql+psycopg://app:app@127.0.0.1:5432/app
RABBITMQ_URL=amqp://app:app@127.0.0.1:5672/
GITHUB_WEBHOOK_SECRET=local-secret
GITHUB_APP_ID=1
GITHUB_APP_BOT_LOGIN=reviewer[bot]
GITHUB_API_URL=http://127.0.0.1:9999
ENV
# any RSA key: the stub does not check the App JWT
echo "GITHUB_APP_PRIVATE_KEY=\"$(openssl genrsa 2048 2>/dev/null)\"" >> .env.local

uv run --env-file .env.local alembic upgrade head
uv run --env-file .env.local python -m app.bootstrap.seed_prompts
docker compose exec -T postgres psql -U app -d app -v ON_ERROR_STOP=1 <<'SQL'
INSERT INTO workspaces (id, name, daily_budget_usd) VALUES (gen_random_uuid(), 'Local', 0);
INSERT INTO provider_installations (id, workspace_id, provider, external_id, metadata)
  SELECT gen_random_uuid(), id, 'github', 17, '{}'::jsonb FROM workspaces WHERE name = 'Local';
INSERT INTO repositories (id, provider_installation_id, external_id, full_name,
                          default_branch, web_url, wait_for_ci)
  SELECT gen_random_uuid(), id, 101, 'smoke/webhook-smoke', 'main',
         'https://github.com/smoke/webhook-smoke', 'never'
  FROM provider_installations WHERE external_id = 17;
INSERT INTO rule_versions (id, repository_id, version, rules, checksum, is_active)
  SELECT gen_random_uuid(), id, 1, '[]'::jsonb, repeat('a', 64), true
  FROM repositories WHERE external_id = 101;
SQL
```

Then start each long-lived command in its own terminal and leave it running:

```bash
uv run python scripts/github_stub.py                                      # terminal 1
uv run --env-file .env.local uvicorn app.main:app --port 8000             # terminal 2
uv run --env-file .env.local python -m app.webhook_worker                 # terminal 3
```

In a fourth terminal, send the delivery and read the Run:

```bash
GITHUB_WEBHOOK_SECRET=local-secret uv run python scripts/webhook_smoke.py
# Poll the local stub result; do not wait for a fixed worker interval.
result=
for attempt in $(seq 1 40); do
  result=$(docker compose exec -T postgres psql -U app -d app -tAc \
    "SELECT state, head_sha, trigger, engine, message_published_at IS NOT NULL FROM runs WHERE message_published_at IS NOT NULL")
  if [ -n "$result" ]; then
    printf '%s\n' "$result"
    break
  fi
  sleep 1
done
test -n "$result"
```

After the sweep the query shows one Run: `queued`, head `aaaa…`, trigger
`webhook`, engine `fast`, published `t`. In the worker terminal, after the `INFO:<logger>:`
prefix, the delivery line reads (ids vary):

```text
GitHub webhook delivery <delivery_id> event=pull_request status=projected_pr detail=action=labeled pr=<pull request id> head=aaaaaaa: enqueued run=<run id>
```

`enqueued` has no reason, so no parentheses follow it (see "Outcome log" below). A deferred
delivery prints the same prefix with another status, such as
`status=ignored_unknown_repository`, and ends with `retry_at=`. The repository waits for no CI
(`wait_for_ci = never`), so the label alone starts the Run.

The review worker is not needed for this check: started with the same `.env.local`, it would
claim the Run and fail at its first GitHub read of the PR, which the stub answers only in the
shape the webhook worker needs. Against a real PR it
reviews only with `LLM_*` set: without `LLM_MODEL` the Run takes all three attempts and ends
`failed` / `llm_unavailable`, and local models have a fixed 90 s call timeout and may need
`prompt_json` (README, "LLM gateway").

## How the worker handles deliveries

The worker scans the durable PostgreSQL queue immediately on startup. Saving a new
receipt, OAuth installation reconciliation (`wake_receipts`) and a rules status request
(`request_rules_refresh`, see "Rules status reads" below) send an empty
`NOTIFY webhook_work_available` in the same transaction as their queue change.
PostgreSQL delivers the hint after commit and discards it on rollback; duplicate
receipt insertion and OAuth updates matching no receipts send no hint.

One dedicated autocommit connection runs `LISTEN`. Once LISTEN is registered,
including after every reconnect, the listener requests another queue scan to cover
receipts committed while it was disconnected. An idle worker wakes on a hint or
on the existing 30-second fallback timeout. The timeout also finds retries when
they become due. A full error-free provider batch of 100 deliveries requests immediate continuation,
yielding to the other tasks first; errors apply the provider cooldown described above. Repeated hints coalesce into one event; each scan still
uses the existing claim tokens and five-minute leases. The event is cleared before
scanning, so a hint received during dispatch survives the transition back to waiting.

Notifications are transient hints; PostgreSQL receipts remain the durable queue.
A listener connection failure is logged and retried after five seconds, while the
worker keeps its periodic scans and heartbeat. Shutdown cancels and awaits the
listener, closing its connection before publisher and database cleanup. Purge and
revival still run on the first pass and hourly on monotonic time; frequent hints do
not postpone that maintenance. A hint speeds up the next scan of an idle worker:
ongoing dispatch, retry eligibility and GitHub calls still determine when onboarding
finishes. The local smoke recipe polls for its result with a 40-second diagnostic
bound; that bound is not a production onboarding guarantee.

The worker serializes each PR's event projection with a PostgreSQL session advisory lock on an
autocommit connection and stores the result in a separate short transaction, so the GitHub call
never spans a database transaction. Acquisition uses `lock_timeout = 10s`
(`SqlAlchemyPullRequestProjectionLock` in
[`github_pull_request_projection.py`](../app/modules/reviews/infrastructure/github_pull_request_projection.py)).
`ReceiveGitHubDelivery` applies a 240 s dispatch timeout with `asyncio.wait_for`.
On timeout it starts cancellation and waits for cancellation to complete. The lock
context releases the session lock in `finally` during cleanup and resets
`lock_timeout` before returning the connection. Cancellation and DB unlock cleanup
can extend actual lock hold time beyond 240 s; this is a dispatch timeout, not a hard
wall-clock ceiling on lock ownership. A lock acquisition timeout
follows the failed-dispatch retry path described below. `labeled` / `unlabeled` of the
`ai-review` label (events sent by the App's own bot are ignored) and `synchronize`, `closed`,
`reopened`, and `edited` fetch the current GitHub PR once while holding that lock; `opened` is
applied from the payload. Label events and `synchronize`, `closed`, and `reopened`
reconcile `ai_review_labeled` from that PR's current labels, so a closed PR keeps its
label state; a new Run needs an open PR, since CI eligibility and the no-CI sweep consider
only open PRs (`docs/PIPELINE_SPEC.md` §8.2);
`edited` updates metadata only. The issue timeline is never fetched:
`review_requested` and `review_request_removed` are dropped as irrelevant. A pull request payload
whose repository name is outside `owner/repo` (the same shape as for installation events, below)
is invalid: the outcome line reports `invalid_payload fields=repository.full_name` (see "Outcome
log") and the receipt is acknowledged. A failed dispatch (for
example a GitHub error or the 240 s dispatch timeout) releases the receipt for a retry after
30 s; the third failure marks it failed and it is no longer replayed (if the release itself fails,
the receipt keeps its claim until the 5-minute lease lapses and the attempt counter does not
advance). Once that mark is committed, the worker logs a WARNING after the failure line,
`GitHub webhook delivery <delivery_id> failed after its last attempt: <ExceptionClass>`
(see "Failure log" below). It also projects
installation events. A delivery for an unknown installation or repository, or for an
installation event whose repository details or installation token GitHub cannot answer, is
deferred instead, see "Deferred deliveries" below.

Runs (T1, T6). Label, `synchronize`, `reopened`, `check_suite`, `workflow_run` and
`status` deliveries go through `TriggerFromDelivery` and `try_enqueue`: a Run is inserted with
its outbox mark in one transaction and its `review.run/v1` pointer is published to RabbitMQ
after commit with publisher confirms. The broker connection opens on the first Run; a
publication that fails stays in the outbox and the review worker's leader loop replays it.
Cancelling an attempted Run (new head, closed PR) publishes the check-run close signal with
the same delivery. Missing database/broker or partial GitHub App configuration stops startup before
any receipt is claimed. With no App configuration GitHub replay is omitted; a configured
GitLab provider can still replay its own receipts.

Rules status reads (api#150). The worker also reads `.review/rules.md` of the default branch
for the rules status page (`GET /api/repos/{repo_id}/rules-status`; the API process holds no App
key, `docs/SECRETS.md`). A read is requested by a marker on the repository's
`repository_rules_status` row: onboarding writes it in the sync transaction, a `push` to the
default branch writes it while its receipt is dispatched, GitHub App reinstall rebind writes
it for each moved repository, and the API writes it on a GET that finds no result, one older
than 10 minutes, or a retryable failure older than 30 seconds. Each
writer sends `NOTIFY webhook_work_available` in the same transaction, so the hint wakes the same
scan as a receipt. Every scan, the first one after startup included, then claims up to 20
requests with a five-minute lease, reads each repository outside any transaction (the default
branch from `GET /repos/{owner}/{repo}`, its full commit SHA, the tree and the blob by SHA,
RULES_FORMAT_SPEC §3.1) and stores the result in a short transaction. A request written during
the read gets a new time on the claimed row, and the save clears only the claimed time, so the
request survives and is answered by the next scan. The save also checks that the claim is still
its own (the lease end it wrote): a read whose lease ended and whose row another worker claimed
is dropped with a warning instead of overwriting the newer result. A read that raises is stored
as `unavailable` with `policy_fetch_transient`, so a GET asks again after 30 seconds. For a rate
limit or 5xx, a supplied `Retry-After` and, when `X-RateLimit-Remaining: 0`, a readable
`X-RateLimit-Reset` set the stored diagnostic delay to the longer available value, even below
30 seconds. The GET retry pause is at least 30 seconds.
A 5xx remains `policy_fetch_transient`; a secondary rate limit without a readable
`Retry-After` or `X-RateLimit-Remaining: 0` waits 60 seconds.
The 10-minute age takes precedence, while the stored diagnostic delay is capped at one day.
A repository whose `installation_available` is false is never claimed; its GET answers
`unavailable` with
`policy_access_denied` and requests nothing. A full batch of 20 runs the next scan at once, like
100 deliveries. The reads run inside the scan, one after another, so while they last no receipt
is claimed. A typical worst-case estimate for steady-state reads is 20 reads × 5 GitHub
requests (repository, commit SHA, root tree, `.review` tree, blob) × the 10-second request
timeout, about 17 minutes for one batch. This is
not an overall deadline: httpx applies the 10-second timeout to each request phase, and a cold
installation-token POST adds another request. This is accepted for the MVP with one replica;
a slow batch also outlives the five-minute lease, which is harmless there because no other
worker takes the claims over. One line per read is logged: `Rules status of repository <id>: <status>
[<code>]`, never the text. A `push` to another branch or a tag is `ignored_irrelevant_event` with
detail `not_default_branch`; a push to a repository that is not connected is
`ignored_irrelevant_event` with detail `unknown_repository` and is not deferred, because
connecting the repository requests a read anyway.

Index updates (api#143). A `pull_request.closed` delivery with `merged=true` whose base ref is
the payload's `repository.default_branch`, and a `push` to the default branch, request an
update of the repository's graph index. In one short transaction the dispatch resolves the
repository (connected, effective RAG on, GitHub installation not deleted) and, for a live index,
writes the index target (the merge commit, or the push's `after`; a merge without
`merge_commit_sha` writes no target) and the wake-up marker on its `code_index_states` row. The
worker leader wakes the indexing job after that commit (`docs/SYSTEM_DESIGN.md` §7.4); the
dispatch makes no GitHub call and never publishes to RabbitMQ. A merge is requested before the
projection's early return, so a repository with paused reviews still gets it, and a push
requests it independently of the rules read. A failed request is logged and never fails the
delivery: a merge keeps its committed projection and its status, a push still runs the rules
read, and the leader's reconcile catches the index up. The delivery keeps its status;
its detail gains `index=requested` when the request was written, except for a push to a
repository the rules read reports as `unknown_repository`. The index-only fields
`repository.default_branch` and `merge_commit_sha` read as absent when invalid, so they never
reject a `pull_request` delivery. A push that deleted the branch (`deleted` or an
all-zero `after`), a push to another branch or a tag, a close without merge and the other
`pull_request` actions request nothing. Without the Push subscription below, merges and the
leader's reconcile with the default-branch head (`CODE_INDEX_RECONCILE_INTERVAL_SECONDS`, 10
minutes by default) still update the index.

The Push subscription of the GitHub App is a required manual step of the App settings (staging,
dev and sandbox Apps alike; Permissions & events, Subscribe to events, Push). Without it no
`push` arrives, nothing fails, a change of the file shows only through the 10-minute
staleness of a GET, and a direct push reaches the index only through the leader's reconcile
(`docs/SYSTEM_DESIGN.md` §8.2).

Expected push receipt volume. GitHub sends `push` for every branch and tag of every connected
repository, and each delivery is stored as a receipt and kept 30 days like any other (see
Retention), although most of them end as `not_default_branch`. The volume is one receipt per
push: roughly the number of commits pushed by the team per day (CI bots and force pushes
included), usually more than the `pull_request` receipts. On staging, with a few course
repositories, that is tens to a few hundred receipts a day. If it grows enough to matter for
the receipt table, dropping non-default-branch pushes before storing them is a separate change.

Repository visibility. The public README badge shows a repository only when
`repositories.private` is `false` and was confirmed within 72 hours (#454, `docs/SYSTEM_DESIGN.md`
§8.2). Every write carries the time the flag was known, in `private_observed_at`, and only a newer
one applies; a tie goes to the side that closes. An event takes the `received_at` of its receipt,
which a retry or a revival keeps, so an old delivery loses to a later change.

- `repository.privatized` and `publicized` overwrite the flag; `renamed` writes `full_name` and
  `web_url` under `full_name_observed_at`; `transferred` arrives only at the new owner's installation,
  so it moves no row and clears the flag wherever a GitHub installation holds that repository id. One
  short transaction each, no GitHub call. A repository that is not connected ends as
  `ignored_irrelevant_event` with `detail=unknown_repository`; the other `repository` actions end as
  `ignored_irrelevant_event`.
- `installation.suspend` clears the flag of every repository of the installation, because no event
  arrives until the suspension ends; `detail=unknown_installation` when it has none.
  `installation.unsuspend` does nothing.
- Each supported `pull_request` action passes `repository.private` of its payload before any early
  return: it fills `NULL` or closes, never opens. A failed write is logged and does not fail the
  delivery. An absent or invalid value teaches nothing and never rejects the payload.
- The hourly maintenance pass reads up to 50 connected repositories not confirmed for 24 hours,
  oldest first, by `GET /repositories/{id}`, outside any transaction, with a time taken before the
  batch. 200 writes the flag and the name; any other final answer, and a token GitHub refuses with
  403 or 404, write `NULL`, so the row steps back a day. A network error, a 5xx, a 401, a 429 or a
  rate limit (`Retry-After`, `X-RateLimit-Remaining: 0`), and an unexpected error in the read, is a
  failed read: it keeps the flag and writes only `private_read_failed_at`, and three of them end the
  pass, so an outage holds the scan for a few timeouts only. The queue orders by the later of the
  last read and the last failure, so a repository that fails for days goes behind the others and
  cannot hold their reads back; the log line of each failed read names it.

The Repository subscription of the GitHub App is a manual step of the App settings (staging, dev
and sandbox Apps alike; Permissions & events, Subscribe to events, Repository). It needs no new
permission, `metadata: read` is enough. Without it nothing fails: a change of visibility or name
reaches the badge with the next maintenance read, within a day.

Installation events. GitHub sends each repository of `installation.created`,
`installation_repositories.added` and the removal events as `id`, `node_id`, `name`,
`full_name` and `private` only. The parser requires `id` and `full_name` and ignores the
rest; `default_branch` and `html_url` are used only when both are present. `full_name` must
have the form `owner/repo`, because it goes into the path of GitHub requests that carry the
installation token: exactly one slash, no dots in the owner (underscores are allowed, as in
Enterprise Managed User logins), and a repo that does not consist of dots only (`.github`
and `repo.js` pass, `.` and `..` do not). Every adapter that puts a repository name into a
request path builds the path with the shared builder in
`app/common/infrastructure/github_repository_path.py`, which rejects a name of another shape
before a token is minted or a request is sent, so it also protects rows stored before the
parser checked the name. The tree adapter encodes the default branch with it (`.` and `..` are
rejected), and the check-run and run-source reads pass their commit SHAs through it;
`get_blob` and the CI adapter keep their own SHA checks, and the installation id in a path is
an integer. When either of `default_branch` and `html_url` is
missing, the worker reads both with `GET /repos/{full_name}` using the installation token
before it fetches the tree, outside any database transaction. A read that GitHub cannot
answer (the token request or `GET /repos` fails with a network error, a timeout, a 404, a
5xx or any other HTTP error status) is an outage and defers the delivery, see "Installation
event failures" and "Installation token failures" below. A `GET /repos` answer that is HTTP
200 but is not JSON or lacks the default branch or web URL (never stored as an empty value),
a malformed token response and an App key that cannot sign are not outages: they fail the
dispatch (retry after 30 s, three attempts in total, then `projection_failed_at`, never
replayed). `deleted` and `removed` make no GitHub
request; in the transaction that records the delivery they also purge the graph index of
every repository that lost access (#143, SD §6.9): the `repositories` rows stay, a repeated
delivery changes nothing, and a purged index keeps its first reason other than `ttl`. The
worker leader's garbage collection runs every interval and keeps running on consecutive
leader ticks until drained; the target is physical deletion of the index rows within an
hour.
An installation payload that fails validation is logged at WARNING (delivery, event,
action as a plain token or `-`, installation id, the total error count and the first ten failing
field names and messages, never their values) and its receipt is marked projected, so it is not
replayed. One invalid `full_name` among N repositories therefore drops the whole event at
the parser, the valid repositories included.

Installation event failures. Repositories are processed independently, except that a token
failure skips the repositories that have not started (see "Installation token failures"). One
that cannot be read (a 404 right after the repository was created, a rename or a removal, for
example) does not discard the others: the readable ones are saved in one transaction, each failure
is logged at WARNING (installation id, repository id, full name, error type and, for an
HTTP error, its status code, for unreadable details or a token failure those of the error
behind them; never the message or URL), and the first error in event order is then raised.
That error decides the path of the receipt. Unreadable details and a token request GitHub
could not answer defer the delivery like an unknown installation (`deferred_repository_details`:
retried after 5 minutes, then revived once an hour, see "Deferred deliveries" below). Despite
their names, that status and the dispatcher's WARNING `Repository details unavailable for
installation <id>: <reason>` cover both causes: the reason is the HTTP status or exception
class of unreadable details, or `GitHub installation access token unavailable`, never the URL
or the token. A failed tree request, a malformed token response or an App key that cannot
sign, the 240 s dispatch timeout and any other error take the failed-dispatch path above
(retry after 30 s, three attempts in total, then `projection_failed_at`). So a failed tree
request of an earlier repository fails the delivery even when a later repository's details
are only unavailable, and unavailable details of an earlier repository defer it even when a
later tree request failed. Every retry or revival replays the whole event, which is safe to
repeat: every eligible repository that was read is upserted again, setting
`installation_available=true` while preserving its existing `enabled` preference and
manual pause. A repository in a unique deleted archive under the same numeric account
and Workspace waits for fresh OAuth confirmation of its exact external ID: sync returns
an explicit deferred result, creates neither a clean target nor default rules, and grants
no access. This defers only PostgreSQL onboarding: the projector may already have
issued the GitHub tree GET and labels POST before sync decides to defer.
A persisted exact personal repo grant for the new installation can
explicitly accept a clean target when that fresh OAuth snapshot omitted numeric account
identity and therefore did not authorize archive transfer (SYSTEM_DESIGN §6.9).
The receipt may finish normally; a later fresh OAuth authorizes the rebind.
With partial persistence, replaying already saved repositories is the normal path of a
partly failed event. The label request is sent
again and a 422 (label exists) counts as success. A 404 caused by replication lag therefore
heals on a later attempt. A repository whose tree keeps failing is a residual risk: a receipt
that failed for good is not replayed, and neither the hourly revival nor `wake_receipts`
clears that mark.

Installation token failures. The cache of installation tokens is cold after a restart or an
expiry, and the parallel repositories then share one token mint:
`GitHubAppInstallationAccessTokenProvider` keeps one exchange in flight per installation, and
every caller that waits for it receives its token or its error. A failed exchange is not
remembered, so the next call after it exchanges again, and a waiter that is cancelled (by the
dispatch timeout, for one) leaves the exchange running for the others. A failure to obtain
the token, such as a suspended installation or a revoked or invalid App key, concerns the
whole installation, not one repository. The details, tree and label adapters report it as
`InstallationAccessTokenError`, and the projector then skips the repositories that have not
started, while the running ones finish, the readable ones are saved and the first failure in
event order is raised as before. When GitHub could not answer the token request (a transport
error, a timeout or an error status, such as the 401 of a revoked App key), the error is
transient and the dispatcher defers the delivery like unreadable details (see "Installation
event failures"). A malformed token response or an App key that cannot sign is permanent, as
for details: the repositories that have not started are still skipped, but the delivery takes
the failed-dispatch path. One
WARNING with the installation id and the count covers the skipped repositories, which get no
WARNING of their own, and the WARNING of a failed repository names the type and status of the
original error. A failed attempt therefore costs about one mint, not N: about three per cycle
of three attempts, and for a transient failure a cycle about once an hour for up to 7 days,
plus a cycle per login. A
failed label request is still only logged, unless the token behind it failed: a token failure
at the label request is a failure of that repository like any token failure. The repository
is not saved in this attempt, the repositories that have not started are skipped, and the
first failure in event order decides the path (transient: deferred and retried; permanent:
failed). So a transient token failure at the label request of the last repository alone
defers the delivery instead of onboarding it without that label. The pull request and CI
adapters, and the review worker that shares the provider class, still see the original HTTP
errors, so a token outage fails their dispatch instead of deferring it.

Installation event budget. The dispatch of a receipt is limited to 240 s. Up to four
repositories are processed at a time (details, tree, label), and the label requests are
spaced at least 0.8 s apart, 75 a minute, on top of that. GitHub allows 80
content-generating requests and 900 points (a POST costs 5) a minute, and the labels are
the bottleneck. A slot stays held while its repository waits for the label pacer, so the
throughput is min(1 / 0.8 s, 4 / (G + P)) repositories a second, where G + P is the
details, tree and label-request latency of one repository. While G + P stays below about
3.2 s the pacer is the limit: 200 repositories take about 160 s. The label lane alone
allows 240 s / 0.8 s = 300 repositories; the ceiling of about 280 leaves about 16 s of the
budget for the details and tree requests of the first repositories and for the commit.
Slow large trees raise G + P and lower that ceiling, so 160 s is the best case, not a
guarantee. (The 10 s httpx timeout applies to each phase of a call, connect, read, write
and pool, not as a total deadline, so one call can take longer than 10 s.) The pace
belongs to the label adapter, which the worker creates once, so it is shared by every
event of the process. When the timeout fires it cancels the whole event before the
commit: nothing is stored and the receipt takes the failed path above. The worker's sweep
handles receipts one at a time, so an onboarding of about 160 s delays the other
deliveries queued behind it.
`GET /installation/repositories` is not used: it would replace one of the three calls per
repository, an `added` event needs the ids filtered out of it, `repository_selection=all`
needs every page, and it does not touch the label requests, which are the bottleneck.

Empty repositories. The tree request of a repository without a commit answers 409
("Git Repository is empty."). A 409 whose JSON `message` contains `repository is empty`,
compared case-insensitively, is read as an empty tree, so the repository is connected with no
recognised languages and `select_default_rule_set` picks `backend`, as for any tie. Any other
409 is an error like any other status, so a retry can heal it and an unrelated 409 does not
freeze a repository as empty. The default rule set is chosen once, at the first connection:
`OnboardRepository` returns the existing active rule version before it reads the languages,
and connecting the repository again restores App availability on the same row without
changing its rules or user pause. It does not merge an established clean target with
an archive; late deletion after the first OAuth leaves that clean identity permanent
(SYSTEM_DESIGN §6.9).
Nothing recomputes the languages, so an empty repository keeps the `backend` rules, even if
it later gets frontend code, until its rules are replaced by another path; there is no
automatic path.

Residual risks of the budget. GitHub also caps content-generating requests at 500 an hour.
A retry or a revival sends the label request again for every repository of the event that
was read (a 422 is a success, but it still counts as a request). A repository that failed
never reaches its label POST, so three attempts at N repositories make at most 3N - 2 POSTs
(one repository failing twice and healing on the third attempt) or 3 × (N - 1) (one that
keeps failing). Both pass 500 from N = 168, so about 170 repositories; label POSTs made in
the same hour for other events share the same 500 budget. A repository whose details stay
unreadable keeps the delivery deferred, and the hourly revival runs another cycle of three
attempts about once an hour for up to 7 days after the delivery was received (see "Deferred
deliveries"), so an event of about 170 or more repositories with one such repository can
hit the cap every hour for up to 7 days. Once the cap is reached the label POSTs answer 403
(or 429); each is logged and is not fatal, and the repositories are connected without the
label. The other residual risks are described above: a receipt that failed for good is not
replayed, a replay enables a repository again, the sweep handles receipts one at a time, and
one invalid name drops the whole event at the parser.

Outcome log. Before projection, `api` logs receipt admission with the common format
`<Provider> webhook receipt <delivery_id> status=<pending|duplicate>` (for GitHub, GitLab and
Bitbucket). The process calls `logging.basicConfig(level=INFO)` and, once a delivery has been
processed and its receipt updated, writes one INFO line to the `webhook-worker` log, so the log
shows why a label produced no Run:

```text
GitHub webhook delivery <delivery_id> event=<event> status=<status> detail=<detail> [retry_at=<time|none>]
```

`status` is the dispatch status: `projected_pr`, `processed_ci`, `onboarded`,
`requested_rules_refresh` (a `push` to the default branch, see "Rules status reads"),
`updated_repository_visibility` (see "Repository visibility"), the final
`ignored_irrelevant_event` and `ignored_invalid_event`, or a deferral
(`ignored_unknown_installation`, `ignored_unknown_repository`, `deferred_known_event`,
`deferred_repository_details`, retried as described in "Deferred deliveries" below;
`deferred_run_trigger`, retried every 30 seconds without a poll-count limit until Run A reaches a terminal
state (without artificial 1-hour ceiling, see "Superseded heads" below); a deferral carries `retry_at`.
`detail` is `-` or the reason; a delivery that requested an index update ends it with
`index=requested` (see "Index updates"). For a `pull_request` event it starts with `action=<action>`, so
`labeled` and `synchronize` can be told apart (an ignored action, such as `ready_for_review`,
shows only that). For a Run trigger (label, `synchronize`, `reopened`, CI events) the rest is
`pr=<pull request id> head=<first 7 of the head sha>: <status>[ (<reason>[: <detail>])][ run=<run id>]`:
`enqueued` and `publication_pending` have no reason and end with `run=`, every other status has
a reason in parentheses and no `run=`. A CI event joins one such outcome per open PR on that
head with `; ` (and has no action):

| status | reason | meaning |
| --- | --- | --- |
| `enqueued` | | the Run was inserted and published (`run=<id>`) |
| `publication_pending` | | the Run was inserted (`run=<id>`), the broker publish failed; the review worker's leader loop replays it |
| `ineligible` | the CI gate reason: `ci_blocked` (a foreign check suite or the commit status is not green), `waiting_for_ci` (no CI evidence yet: with `wait_for_ci = always`, with `auto` while the label or head time is unknown, or with `auto` still inside the 2-minute window), `label_not_active`, `stale_head`, `stale_state`, `closed_pr`, `disabled_repository`, `unknown_pr` | the gate decided not to start a Run |
| `unconfigured` | `missing_installation`, `missing_rules` (no active rule version), `missing_prompt` (no active `review.system` prompt and none pinned) | the repository lacks what a Run needs; a new label or CI event does not change that |
| `stale` | `pull_request_gone`, `repository_gone`, `state_changed` (the PR changed between the gate and the locked read) | the decision no longer matches the current PR |
| `deferred` | `active_run` (a different head still has an active queued, running or publishing Run; running/publishing Runs complete to establish incremental diff base, queued Runs cancel via T6, SD §6.3, [`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.4) | the receipt stays retryable until the blocker reaches a terminal state (governed by attempt deadlines and reconciler; without artificial 1-hour ceiling, seam in INC §6.4.3), see "Superseded heads" |
| `duplicate` | `active_run` (an active Run exists on this head), `head_already_reviewed` (this head already has a webhook Run) | no second Run is created |

`ci_blocked` and `waiting_for_ci` carry a detail that says what blocks or delays the gate,
for example `ineligible (ci_blocked: check suite app=5111174 queued)`:

| reason | detail | meaning |
| --- | --- | --- |
| `ci_blocked` | `check suite app=<app id> <status>`, or `<status>/<conclusion>` once the suite has a conclusion, then ` (+<n> more)` when `n` more suites block | the first blocking foreign check suite in GitHub's order |
| `ci_blocked` | `commit status <state>` | the combined commit status of the head is not `success` |
| `waiting_for_ci` | `no CI yet` | `wait_for_ci = always`, and the head has no CI evidence yet |
| `waiting_for_ci` | `no CI yet, label or head time unknown` | `wait_for_ci = auto`, but the label or head time is missing, so the 2-minute window cannot start; only CI starts the Run |
| `waiting_for_ci` | `no CI yet, auto start at <time>` | `wait_for_ci = auto` inside the window; `<time>` (ISO 8601, UTC) is 2 minutes after the later of the label and the first sight of the head |

The status, conclusion and state come from GitHub and are logged like `event` below: as is when
they are `[a-z_]`, 1 to 40 characters, and as `?` otherwise.

No-CI sweep. Under `wait_for_ci = auto`, no delivery resolves `waiting_for_ci` when the head
gets no CI: the no-CI sweep in `worker` does (its leader loop, every 30 s, once 2 minutes have
passed since the later of the label and the first sight of the head; a PR without either time
is never picked). It calls the same `try_enqueue` and writes one INFO line per candidate to the
`worker` log, not the `webhook-worker` log, with the same outcome as above:

```text
No-CI sweep pr=<pull request id> head=<first 7 of the head sha>: <status>[ (<reason>[: <detail>])][ run=<run id>][; excluded until the head or label changes]
```

A candidate whose result is neither `enqueued` nor `deferred` gets the suffix: the sweep
excludes it (`ci_status={"sweep":"excluded"}`) and does not pick it again until its head or
label changes, for example
`No-CI sweep pr=<id> head=aaaaaaa: unconfigured (missing_rules); excluded until the head or label changes`.
A `deferred` result gets no suffix and does not exclude the candidate: the sweep reconsiders it
on a later pass. The sweep selects only PRs without an active Run, so it meets `deferred` only
when, after the selection, a Run of another head became active (and continues running to form
the base of the incremental review); while that Run stays active, later passes skip the PR without
a GitHub request, and once it is terminal the PR can be selected again.

Other details: `no open pull request` (a PR event or label whose PR is closed or unknown,
nothing to enqueue), `no open pull request at this head` (a CI event for a head that no open PR
has, for example CI of an old head that finished after a push),
`not an ai-review labeled action`, `label is not ai-review` (a foreign label), and, when the
trigger did not run, the projection result: `projected`, `ignored_stale`, why the repository
cannot take the event (the second table below), or why the projection was ignored, for
example `action=labeled ignored_own_bot` (status `ignored_irrelevant_event`, the receipt is
acknowledged):

| projection result | meaning |
| --- | --- |
| `ignored_own_bot` | the label event was sent by the App's own bot |
| `ignored_identity_mismatch` | the current GitHub PR is not the PR the event names (its id, number, repository or installation differ) |
| `ignored_identity_conflict` | the event's PR id and number belong to different stored PRs |
| `ignored_external_id_mismatch` | the stored PR with this number has another GitHub PR id |
| `ignored_other_label` | a label other than `ai-review`; the dispatcher answers `label is not ai-review` before the projection, so a delivered label does not show it |
| `ignored_unrelated` | remains only for paths the dispatcher already filters (review requests, actions the projection does not handle), so it does not appear for a delivered label |

A pull request or label event whose repository cannot take it is not acknowledged: its status is
`ignored_unknown_repository`, it is deferred like any deferral below (retried after 5 minutes,
three attempts in total, then `retry_at=none`), and the detail names the case, for example
`action=labeled disabled_repository`. The projection tells the cases apart with one extra
database query after the repository lookup misses, without a GitHub call (api#80):

| projection result | meaning |
| --- | --- |
| `unknown_repository` | no installation stores the repository: it was never onboarded |
| `disabled_repository` | the event's installation stores the repository, but disabled (removed from the installation, or turned off in its settings); this wins when another installation stores it too. It is not the CI gate reason of the same name, `ineligible (disabled_repository)` above, which the Run trigger reports for a pull request already stored |
| `other_installation_repository` | the repository is stored, but only under installations other than the event's; pull request events are not checked against the linked installations, so the event's installation may also be unlinked |

GitHub before the repository, one budget (api#80, kept by decision). A label delivery
(`labeled`, `unlabeled`) asks GitHub first, for the installation token and the current pull
request, and looks the repository up only after that; a pull request event that reads the
current pull request (`synchronize`, `closed`, `reopened`, `edited`) does the same. So while
GitHub cannot be reached, even a repository that was never onboarded fails the dispatch
(`failed stage=dispatch category=github_request`) instead of being deferred as
`unknown_repository`. Failed dispatches and deferrals spend the same three attempts
(`projection_attempt_count`), in either order: two deferrals and then a failed dispatch mark
the receipt failed (see "Deferred deliveries"), and two failed dispatches (a `ConnectError`,
for example) and then one repository lookup that misses defer it for good (`retry_at=none`)
after a single real check of the repository. A receipt deferred for good waits for linking
(`wake_receipts`); a receipt marked failed is never revived: neither the hourly revival nor
linking clears `projection_failed_at`, and the sweep claims only receipts without it. Its pull
request gets a Run only from a later delivery, such as a push, a reopen, or the label removed
and added again.

`invalid_payload` (status `ignored_invalid_event`) means the payload could not be parsed into the event's shape,
for example a `labeled` event with an empty `label`; for a `pull_request` event
`action=<action>` precedes it. For a `pull_request` or CI event it is followed by
`fields=<path>,...`, the schema paths of the failing fields (`label.name`,
`pull_request.head.sha`; `label` for a label event without a label, `number` when the top-level
number differs from the pull request's), each once, at most 10, then `+<n>` for the rest:
`action=labeled invalid_payload fields=label.name`. A path segment that is not an identifier
(`[A-Za-z_][A-Za-z0-9_]*`, at most 64 characters) is logged as `?`, a list index as its
number, and an empty path as `?`. A payload that is not a JSON object, or any other rejection,
is plain `invalid_payload`.
The receipt is acknowledged and not retried, and no payload value or error message is logged
with this reason, only field paths; for an installation event the reason stays plain and a
separate WARNING names the failing fields. The line never carries the payload, an installation
token or the webhook secret.

A generic deferred delivery's outcome line ends with `retry_at=<time>`, or `retry_at=none` after the
third attempt, and that final deferral is also logged as a WARNING with its reason, once the
receipt is committed. `deferred_repository_details` is an installation event whose repository
details or installation token GitHub cannot answer; like the other deferrals it is retried
after 5 minutes, at most
three attempts in total. For these deferrals `retry_at=none` means no retry is scheduled:
the receipt waits until something revives it, the hourly revival for installation events or
linking the installation (`wake_receipts`), see "Deferred deliveries" below.
A `deferred_run_trigger` line is different: it ends with `retry_at=<time>` 30 seconds later on
every pass, and the receipt waits until Run A reaches a terminal state (or wakes up earlier via
`pg_notify('webhook_work_available')`). Waiting is finite and bounded: RunGuard enforces bounded
execution deadlines on Run A (lease 5m, attempt deadline 8m, at most 3 attempts with backoff: 30s, 2 min, or longer with explicit `Retry-After > 2m`,
and cancellation via T12 → T6 `superseded` upon requeue after head move), see "Superseded heads" below.

Logged fields. In this line and in the failure line below, `event` and `action` are plain
tokens: a value is logged only when it is `[a-z_]`, 1 to 40 characters, and as `-` otherwise.
`event` is the `X-GitHub-Event` header, which the signature does not cover; the receipt stores
and dispatches it as received, only the log is restricted. The delivery id is the stored
receipt id, the `X-GitHub-Delivery` header (GitHub sends a GUID). Intake answers `400` and
stores nothing unless it is 1 to 255 ASCII letters, digits and `-` (#80), so the id of a
delivery stored since then is logged as received and cannot forge a field of the line.
Receipts stored before that check are not re-validated: their id is logged as stored.

Failure log. When processing a delivery fails, the worker first writes one WARNING line with the
action and a failure category, then the sweep writes its ERROR record
`GitHub webhook projection failed for delivery <delivery_id>` with the traceback. On the last
failed attempt of a dispatch, the final WARNING
`GitHub webhook delivery <delivery_id> failed after its last attempt: <ExceptionClass>` comes
between them. The first line is the greppable outcome, the ERROR record the diagnosis:

```text
GitHub webhook delivery <delivery_id> event=<event|-> action=<action|-> failed stage=<stage> category=<category> error=<ExceptionClass> [outcome=<status> detail=<detail>]
```

For a failed `labeled` delivery the line therefore carries `action=labeled` and the category of
the failure. A `stage=dispatch` line does not prove that no Run exists: the Run may have been
committed and published before the failure (the publish was confirmed and then `mark_published`
failed), and a CI event loops over several pull requests, so a later one can fail after an
earlier one was enqueued. The replayed delivery then reports `duplicate (active_run)`. `error` is
the class name only: an exception message can hold a URL or an identifier, so it is left to the
traceback record, and the line never carries the payload, an installation token or the webhook
secret. The receipt is opaque to the receipt layer, so the action comes from a
reader that the transport adapter supplies (`action_of`): it decodes the payload and returns the
`action` only when it is a plain token (`[a-z_]`, 1 to 40 characters), so free text or a line
break in a payload cannot reach the log. The reader runs for the `dispatch` and `finalize`
stages, including a timeout, and a reader that fails never hides the failure. `action=-` without
a diagnostic record means no error happened: the payload has no action (`status`) or its action
is not a plain token; it also marks a failure while claiming, where the receipt has not been read.
A payload that cannot be decoded is an error: the reader raises, and `action=-` is preceded by
the diagnostic record described below. The same token rule applies to the `action=` that starts
the `detail` of an ignored event in the outcome line.

The line is written even when one of its fields cannot be computed: if the action reader, the
failure classifier or the outcome rendering raises, the field falls back to `action=-`,
`category=internal` or `outcome=-`, and a diagnostic WARNING comes first,
`GitHub webhook delivery <delivery_id> failure line: <field> fell back to <default> after <ExceptionClass>`.
It names the field and the error class only, never the message or a traceback. The original
error, the receipt release and the sweep's ERROR record are unchanged.

| stage | meaning |
| --- | --- |
| `claim` | the receipt could not be claimed; `event` and `action` are `-` |
| `dispatch` | the projection or the Run trigger failed (a GitHub request, the database, the 240 s timeout); a Run may already exist, see above. The receipt is released for a retry after 30 s and the third failure marks it failed; once that is committed, a second WARNING follows the line, `GitHub webhook delivery <delivery_id> failed after its last attempt: <ExceptionClass>`, so the last attempt is told apart from one that is retried; if the release itself fails, the line still names the dispatch error, but the receipt waits for the 5-minute claim lease and its attempt counter does not advance |
| `finalize` | the dispatch finished but updating the receipt failed; `outcome` and `detail` repeat the dispatch result, so a Run may already exist. The claim lapses after 5 minutes and the delivery is replayed; the trigger answers `duplicate` instead of creating a second Run |

The use case maps only `timeout` itself: any builtin `TimeoutError`, which needs no library
knowledge. The other categories come from a classifier that the composition root supplies
(`classify_failure`, in the webhooks infrastructure), because only that layer knows the HTTP
and database libraries; without a classifier every other failure is `internal`.

| category | meaning |
| --- | --- |
| `timeout` | the dispatch exceeded its timeout (240 s), or the dispatch raised another builtin `TimeoutError` |
| `github_request` | a GitHub request failed: a refused connection, a request timeout, or an error status of any kind (401, 404, 5xx); the status is in the traceback record, not in the line |
| `database` | a database error: the connection, a statement or the connection pool |
| `internal` | anything else: our own bugs and failed invariants on a GitHub response (a `ValueError` for an unexpected response, such as inconsistent check-suite pagination or a changed pull request number, a pydantic `ValidationError`, a JSON error); the traceback record tells them apart |

Superseded heads (api#109). Under the incremental review architecture (SD §6.3,
[`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.4, Ч.2 #306),
when a push or `synchronize` event arrives while Run A is already in `running` (after diff snapshot is saved) or `publishing`,
Run A is not cancelled (`cancel_requested` remains false); it finishes execution and publishes
its review on A's commit (before diff snapshot is saved, `running` is cancelled as `superseded` via T11). The seam in `app/modules/reviews/application/try_enqueue_webhook_run.py:288-290`
is modified so that the predicate for `DEFERRED` requires only that an active Run exists for a different
head (`message.head_sha != candidate.ci.head_sha`), regardless of whether `cancel_requested` is true
(removing the requirement for `cancel_requested` to be true).
The dispatch returns status `deferred_run_trigger` with detail `deferred (active_run)`.
Note that `deferred_run_trigger` is a transient dispatcher status and structured log representation,
not a persisted column in `webhook_events` (the delivery is scheduled via `retry_after = now() + 30s`).

When Run A reaches terminal state:
- If Run A succeeded (`succeeded`, T14), `publisher` sends PostgreSQL notification `NOTIFY webhook_work_available`
  and resets `retry_after = now()` strictly for pending receipts of this PR
  (which `webhook-worker` listens to via `webhook_work_listener.py`, alongside periodic 30-second `retry_after` polling),
  waking up `webhook-worker` to claim delivery B and launch Run B as an incremental review
  (`is_incremental = true`, `diff_base_commit = A.head_sha`, T1-INC).
- If Run A terminated with `failed` or `cancelled` without publishing receipts, Run B searches for the latest Run with published receipts per §6.5.1 step 1; if a prior Run with receipts exists, Run B proceeds incrementally from that base, and only if no published Run exists does it fall back to full review (`is_incremental = false`, `incremental_fallback_reason = 'no_prior_published_run'`).
- If Run A was in `queued` (regardless of `attempt`), it is cancelled immediately via T6 (`superseded`).
- In case of rapid series of pushes (e.g. head B arrives, then head C arrives before Run A completes):
  when Run A finishes, delivery B detects head C as current (`ineligible (stale_head)`),
  and only the latest head C is launched.

Delivery B waits until Run A reaches a terminal state. Waiting is safe from hangs because RunGuard enforces strict attempt deadlines on Run A: heartbeat lease 5 min (`LEASE`), attempt deadline 8 min (`FAST_ATTEMPT_DEADLINE`), at most 3 attempts (`MAX_ATTEMPTS`) with backoff (standard backoff retries use two delays: 30s and 2 min; delays of 10 min or longer apply only when explicit `Retry-After > 2m` is returned by provider, `run_failures.py:228-249`), and path T12 → T6 (`superseded`) if Run A is requeued after a new push. If the worker crashes or halts, the reconciler transitions Run A to terminal `failed/lease_expired` after the third attempt (T13), freeing the PR blocker. Under #306 (seam in INC §6.4.3), the artificial 1-hour wait ceiling (`_RUN_TRIGGER_MAX_WAIT` in `receive_github_delivery.py:28` and `:404`) is removed for `DEFERRED_RUN_TRIGGER` so that waiting spans the full lifecycle of Run A until its terminal state without premature failure of delivery B; bounded execution and reconciler guarantee Run A always reaches a terminal state.

The trigger returns typed retry intent separately from its rendered detail. The dispatch
status is `deferred_run_trigger`, for example
`event=check_suite status=deferred_run_trigger detail=pr=<id> head=bbbbbbb: deferred (active_run) retry_at=<time>`.
PR/label deliveries retain the `action=<action>` prefix. If one CI delivery targets several
PRs, any temporarily blocked target keeps the whole receipt retryable; already-enqueued or
reviewed targets are safe to replay. The no-CI sweep treats `deferred` alike: it does not
exclude its candidate, and every other result except `enqueued` does, see "No-CI sweep"
above.

After dispatch, a short receipt transaction verifies the claim token, clears its lease and
token, resets `projection_attempt_count` to zero, and commits a `retry_after` 30 seconds
later. A successful waiting dispatch breaks the sequence of dispatch failures, so three
consecutive failures still mark a receipt failed, but failures separated by successful
waits do not accumulate. Ordinary repository/installation deferrals keep their existing
attempt policy. Waiting has no poll-count ceiling: waiting while Run A completes does not
finish the receipt. The existing worker poll processes it when due; a restart uses the saved
payload and retry time without needing another webhook. If the process crashes before finalizing
the receipt, its claim becomes available after the five-minute lease. A lost claim raises;
it does not report a successful release. Pending waits are not finished receipts and cannot be
purged by finished-receipt retention.

Receipt waiting continues for the duration of Run A's active execution. Because RunGuard
and reconciler guarantee finite execution bounds, Run A cannot block the PR indefinitely.
Once Run A reaches `succeeded` at T14, `publisher` emits `NOTIFY webhook_work_available` and
resets `retry_after = now()` strictly for pending receipts of this PR. For Run A terminating
in `failed` or `cancelled` before publication, delivery B is claimed on its 30-second periodic poll.
If delivery B is still current, Run B is enqueued; if superseded by a newer head C,
delivery B is classified as `ineligible (stale_head)`.

Every retry runs target lookup and current eligibility again. An obsolete B CI event has no
current target after push C; B's success cannot approve C. Current PR label/lifecycle
projection, persisted repository `enabled` and `installation_available`, an installation that
is not deleted, the receipt's origin installation (api#132), current head and fresh GitHub CI
govern any insertion. The retry looks targets up only under the installation the receipt was
received for, and the gate and the locked recheck compare the PR's current installation with
it again (`ineligible (stale_state)`, `stale (state_changed)`). PR/label retry projection
reads the authoritative current GitHub PR, so the old
payload cannot restore B or a removed label. CI uses the existing modes: `always` and `auto`
block on red/pending CI, while `never` deliberately ignores CI. The CI fetch stays outside
DB transactions; the enqueue transaction locks and rechecks its candidate afterward. PR
lifecycle/label evidence still comes from the existing projections, without a new remote
PR polling mechanism for CI events. When eligibility no longer holds or the target is gone,
the CI receipt becomes final without creating a Run. A rebind during the wait is such a case
for a CI receipt: once the receipt's installation is deleted or the repository is stored under
another one, the retry finds no target under the receipt's installation (`processed_ci`,
`no open pull request at this head`), and the receipt is finalized as projected, with no Run,
no GitHub request and no token for the new installation. A PR/label receipt defers instead:
`other_installation_repository` if the repository is stored only under other installations,
even if the receipt's installation is deleted; otherwise `disabled_repository` for a deleted
receipt installation (see the projection results above). Generic repository refusal on
PR/label projection keeps its existing deferral policy below.

After B is inserted, failed broker confirmation is `publication_pending`, and the review
worker's existing Run outbox recovers that Run. Receipt redelivery, distinct equivalent CI
receipts and concurrent claim attempts cannot insert a second B. A completed B remains
`duplicate (head_already_reviewed)`.

Deferred deliveries. A delivery the dispatcher cannot handle yet (unknown installation or
repository, an event without a handler, or an installation event whose repository details
or installation token GitHub cannot answer) is retried after 5 minutes, at most three
attempts in total, like a
failed dispatch. Deferrals and failed dispatches draw on the same three attempts: two
deferrals followed by one failed dispatch (a failing tree request, for example) mark the
receipt failed. After the third deferral it is deferred (`projection_deferred_at`) and the
sweep no longer selects it until something revives it with a fresh attempt budget. Once an
hour, in the same tick as the purge, the worker revives the installation-event receipts
(`installation` and `installation_repositories`) of linked installations that have been
deferred for at least 45 minutes and were received within the last 7 days
(`ReviveDeferredInstallationDeliveries`). The revival covers installation events only:
pull-request and label deliveries deferred with `ignored_unknown_repository` during the same
outage are still revived only by linking (`wake_receipts`, below). CI deliveries
(`check_suite`, `workflow_run`, `status`) are not generically deferred by an outage: a
dispatcher composed without a Run trigger (no broker publisher or no App id) returns
`deferred_known_event`. The GitHub provider requires its complete App configuration;
`RABBITMQ_URL` is required for the process, while GitLab-only replay needs no GitHub App. Their supersession waits use the separate `deferred_run_trigger` path above.

An `installation_repositories.added` event that later brings their repository in does not
wake them either, by decision (#70). `webhook_events` has no repository column, so waking
them on `added` would mean waking every deferred delivery of the installation. Re-enabling
the repository in its settings (`PATCH /api/repos/{repo_id}`) does not wake them either: a
receipt with attempts left is retried every 5 minutes anyway, and one deferred for good is
revived only by `wake_receipts` at a GitHub login, since the hourly revival takes installation
events only. The cost: a PR labeled during the outage gets no Run until its next push
(`synchronize`), a reopen, or the label removed and added again; a CI event alone does not
create one, since it only matches a PR already stored with that head.

An installation-event receipt (`installation`, `installation_repositories`) is revived at the
first hourly tick that comes at least 45 minutes after its deferral. A revived receipt
spends its three attempts within about ten minutes, so that is usually the next tick and the
receipt is retried about once an hour; when it was deferred less than 45 minutes before a
tick (its first deferral, a cycle started by a login, a worker restart that shifts the tick,
or a slow sweep), it is the tick after that, up to about two hours later. An outage of the
details read or of the token request therefore heals on its own, with no login, about an
hour after it ends, unless the last attempt of a cycle fails the dispatch instead (a failing
tree request, a malformed token response or an App key that cannot sign, the 240 s dispatch
timeout or a database error; a failed label request is only logged, unless the token behind
it is permanently unusable, while a transient token failure defers the delivery again): the
receipt is then marked failed (`projection_failed_at`), and neither the revival nor a login
brings it back. The 45-minute delay and the 7-day window are the parameters the tech lead
approved (api#71): a GitHub outage longer than a week is not a transient failure, and a
`GET /repos` 404 for a week means the repository is gone. Linking the installation
(`wake_receipts`, which runs at every GitHub login of a user whose token lists the
installation) clears the mark of every deferred delivery of the installation, whatever its
event or age. Residual risks: every attempt runs the event again for all of its
repositories, those already saved included (see "Installation event failures"), and each
readable repository costs a details read, a tree read and a label request, the unreadable
one its details read, so an event of N repositories with one that stays unreadable costs
about 3 × (N - 1) + 1 GitHub requests per attempt, three attempts an hour for 7 days after
it was received, plus three attempts per login; the label POSTs of the saved repositories
repeat on every attempt (see "Residual risks of the budget"). A revived
`installation_repositories.added` is applied hours or days late without an ordering check
against a later `removed` event of the same repository, so a public repository can come back
enabled after it was removed from the installation (a private one answers 404 and stays
deferred); the 5-minute retries and `wake_receipts` already had this gap. Outside the 7-day
window only a login or a delivery with a new GUID revives a receipt, and one nobody revives
is deleted 30 days after its last `projection_deferred_at` (see Retention). Its repositories
that no earlier attempt saved are then stored only by a delivery with a new GUID, for example
after removing and re-adding the repository in the installation settings; a redelivery of
the same GUID is ignored as a duplicate. Each sweep that selects at least one delivery logs
how many it handled, deferred and deferred for good
(`GitHub webhook sweep: N handled, M deferred, K deferred for good`); a sweep with nothing
due logs nothing. K counts the final deferrals and is part of M; each of them also logs
`GitHub webhook delivery … deferred after its last attempt`. A dispatch that fails on its
last attempt is not in any of the three numbers: it logs its own
`… failed after its last attempt` WARNING. A revival that resets receipts
logs how many.

Retention. Finished receipts (projected, failed, or deferred and not revived since) are deleted
30 days after they finished; the worker runs the purge once an hour. The receipt purge is one `DELETE`
without a batch limit and without an index on its condition, by decision (#70): with a few
installations the table stays small and the hourly scan is short. It counts the deleted rows
from the statement's row count and returns no ids (no `RETURNING`), so a large purge does not
load its ids into the worker. Add a batch limit and an index on the finished timestamps once
the table holds about one million rows or one purge takes longer than 10 seconds. Neither is
logged: check the size with `SELECT count(*) FROM webhook_events` and the duration with
`EXPLAIN ANALYZE` of the purge query inside a transaction that is rolled back, since
`EXPLAIN ANALYZE` executes the `DELETE`:

```sql
BEGIN;
EXPLAIN ANALYZE DELETE FROM webhook_events
WHERE projected_at < now() - interval '30 days'
   OR projection_failed_at < now() - interval '30 days'
   OR projection_deferred_at < now() - interval '30 days';
ROLLBACK;
```

Removal effects have a separate idempotency marker per delivery in
`github_installation_removal_effects` (`GitHubInstallationRemovalEffect`). The webhook
receipt/idempotency infrastructure owns its model and retention; the repository adapter
records the marker in the same transaction as disabling repositories and revoking grants.
Receipt finalization happens separately. If finalization fails after the removal commits,
the marker prevents replay from revoking access restored by a later OAuth reconciliation.

In the same hourly purge transaction, after deleting finished receipts, the worker deletes
markers only when `created_at < before`, using the same cutoff (the worker's current time
minus 30 days), and no `webhook_events` row with the same `delivery_id` remains.
`created_at` is a non-null, timezone-aware timestamp with database default `now()` and an
index for the cutoff. A marker at the cutoff or newer is retained; an older marker is
retained while any matching receipt exists, including a pending, leased, or recently
finished receipt. An expired finished receipt and an old marker can be deleted together,
and rollback preserves both. Marker cleanup also runs when no receipts were deleted. This
bounds retention for orphaned markers, but does not impose an age limit while a receipt
remains replayable. The separate installation access revocation records in
`github_installation_access_revocations` are not covered by this purge.

The `Purged N finished GitHub webhook receipts` line (written only when N > 0) and the purge
return count include receipts only, not removal markers.
