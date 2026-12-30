#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR
# Acceptance evidence of the monitoring stack (#186, docs/MONITORING.md §10), run on the host by the
# manual workflow monitoring-acceptance.yml after deploy.sh. It changes nothing on the host except a
# scratch database of the restore drill, dropped at the end, and, with SEND_TEST_ALERT=1, one test
# alert to the team chat. The run log is public: the report carries counts, names and the first line
# of an error only, never passwords, row content or the DETAIL of an error.
#
# Every check runs to the end; the failed ones are listed in the summary and fail the run. The last
# line of a run without a failed check is "all checks passed".
#
# Inputs (environment):
#   API_DIR                         application dir with .env (/opt/dmc-268-api-staging)
#   MONITORING_DIR                  this stack's dir with the .env of deploy.sh, default: the
#                                   directory of this script
#   SEND_TEST_ALERT                 1: send one test alert and wait until Telegram accepts it; default 1
#   RUN_URL, RUN_ID                 link and id of the workflow run, put into the test alert
#   ALERT_DELIVERY_TIMEOUT_SECONDS  wait for Telegram, default 360: longer than group_interval (5 min),
#                                   since any event alert of staging in the last 5 min keeps the
#                                   group of the test alert open (the event route groups by
#                                   environment only)
#   ALERT_POLL_SECONDS              interval of the Alertmanager metric reads, default 10
#   RUN_BUDGET_SECONDS              time for every client call and the alert wait, default 900 (15 min)
#
# Needs timeout(1) of coreutils on the host. Every client call is limited and cut to what is left of
# the run budget, so hung clients fail their checks and the run still prints its summary before the
# command_timeout of the workflow (20 min); past it the SSH step is killed and the report is lost.
# Only the drops of the scratch database and the check that it is gone run past the budget: at most
# four calls of 70 s (60 s + 10 s --kill-after). The last call inside the budget may also take up to
# 10 s --kill-after past RUN_DEADLINE, so the run ends within 900 + 10 + 4 * 70 = 1190 s (< 20 min
# command_timeout).
set -euo pipefail
set +o xtrace

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MONITORING_DIR="${MONITORING_DIR:-${SCRIPT_DIR}}"
API_DIR="${API_DIR:-/opt/dmc-268-api}"
API_PROJECT="${API_PROJECT:-$(basename "${API_DIR}")}"
API_ENV_FILE="${API_DIR}/.env"
COMPOSE_PROJECT="${MONITORING_PROJECT:-dmc-268-monitoring}"
ENV_FILE="${MONITORING_DIR}/.env"
SEND_TEST_ALERT="${SEND_TEST_ALERT:-1}"
RUN_URL="${RUN_URL:-manual run}"
RUN_ID="${RUN_ID:-manual-$(date -u +%Y%m%dT%H%M%SZ)}"
if [[ "${RUN_URL}" == *'"'* || "${RUN_URL}" == *\\* ]]; then
  echo "RUN_URL must not contain quotes or backslashes" >&2
  exit 1
fi
if [[ ! "${RUN_ID}" =~ ^[A-Za-z0-9_-]+$ ]]; then
  echo "RUN_ID must be letters, digits, _ or -" >&2
  exit 1
fi
# Thresholds of the alerts PostgresBackupStale and PostgresBackupOffsiteStale.
DUMP_MAX_AGE_SECONDS=$((26 * 3600))
OFFSITE_MAX_AGE_SECONDS=$((3 * 3600))
ALERT_DELIVERY_TIMEOUT_SECONDS="${ALERT_DELIVERY_TIMEOUT_SECONDS:-360}"
ALERT_POLL_SECONDS="${ALERT_POLL_SECONDS:-10}"
RUN_BUDGET_SECONDS="${RUN_BUDGET_SECONDS:-900}"
RUN_DEADLINE=$(($(date -u +%s) + RUN_BUDGET_SECONDS))
DRILL_DB=restore_drill_acceptance
if ! command -v timeout >/dev/null; then
  echo "timeout(1) not found: install coreutils" >&2
  exit 1
fi

if [[ -f "${SCRIPT_DIR}/env-file.sh" ]]; then
  # shellcheck source=../scripts/env-file.sh
  source "${SCRIPT_DIR}/env-file.sh"
else
  # shellcheck source=../scripts/env-file.sh
  source "${SCRIPT_DIR}/../scripts/env-file.sh"
fi

for file in "${API_ENV_FILE}" "${ENV_FILE}"; do
  if [[ ! -f "${file}" ]]; then
    echo "${file} not found: deploy the application and the monitoring stack first" >&2
    exit 1
  fi
done
setting() { read_compose_env_var "$1" "${ENV_FILE}" || true; }
POSTGRES_USER="$(read_compose_env_var POSTGRES_USER "${API_ENV_FILE}" || true)"
POSTGRES_USER="${POSTGRES_USER:-app}"
DEPLOY_MODE="$(read_compose_env_var DEPLOY_MODE "${API_ENV_FILE}" || true)"
DEPLOY_MODE="${DEPLOY_MODE:-ports}"
POSTGRES_DB="$(setting POSTGRES_DB)"
POSTGRES_DB="${POSTGRES_DB:-app}"
for identifier in "${POSTGRES_USER}" "${POSTGRES_DB}"; do
  if [[ ! "${identifier}" =~ ^[a-z_][a-z0-9_]*$ ]]; then
    echo "POSTGRES_USER and POSTGRES_DB must be lowercase SQL identifiers" >&2
    exit 1
  fi
done
if [[ "${DEPLOY_MODE}" != edge && "${DEPLOY_MODE}" != ports ]]; then
  echo "DEPLOY_MODE in ${API_ENV_FILE} must be edge or ports" >&2
  exit 1
fi
BACKUP_DIR="$(setting BACKUP_DIR)"
TEXTFILE_DIR="$(setting TEXTFILE_DIR)"
TEXTFILE_DIR="${TEXTFILE_DIR:-${MONITORING_DIR}/textfile}"
OFFSITE_BUCKET="$(setting BACKUP_S3_BUCKET)"

COMPOSE=(docker compose -p "${COMPOSE_PROJECT}")
# The files deploy.sh starts the stack with: the expected services come from them.
COMPOSE_FILES=(-f "${MONITORING_DIR}/compose.yml" -f "${MONITORING_DIR}/compose.${DEPLOY_MODE}.yml")
if [[ -n "${OFFSITE_BUCKET}" ]]; then COMPOSE_FILES+=(-f "${MONITORING_DIR}/compose.offsite.yml"); fi
# deploy.sh writes the prod network to .env only with prod; then its scrapers must be running.
if [[ -n "$(setting PROD_API_NETWORK)" ]]; then
  COMPOSE_FILES+=(-f "${MONITORING_DIR}/compose.prod.yml")
  # The prod off-host copy needs both prod and the bucket, like the staging one the bucket.
  if [[ -n "${OFFSITE_BUCKET}" ]]; then COMPOSE_FILES+=(-f "${MONITORING_DIR}/compose.offsite-prod.yml"); fi
fi
FAILED=()
RESULTS=()
# One line of the summary; a failed check fails the run at the end, after every other check ran.
record() {
  local status="$1" name="$2" detail="$3"
  RESULTS+=("$(printf '%-4s  %-30s  %s' "${status}" "${name}" "${detail}")")
  if [[ "${status}" == FAIL ]]; then FAILED+=("${name}"); fi
}
section() { printf '\n== %s\n' "$1"; }
now() { date -u +%s; }
# stderr of a command whose stdout is parsed: a warning of docker compose is not a service name.
STDERR_FILE="$(mktemp "${TMPDIR:-/tmp}/acceptance.XXXXXX")"
DRILL_STARTED=""
# The temporary file, and the scratch database of an aborted drill; the regular drop is checked.
cleanup() {
  rm -f "${STDERR_FILE}"
  if [[ -n "${DRILL_STARTED}" ]]; then drop_drill >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT
# Runs a command with a time limit and reports a timeout as an error line. --kill-after: a client
# that ignores TERM.
bounded() {
  local seconds="$1" started status=0 elapsed
  shift
  started=$(now)
  timeout --kill-after=10 "${seconds}" "$@" || status=$?
  elapsed=$(($(now) - started))
  if ((status == 124)); then
    echo "error: timed out after ${seconds} s" >&2
  elif ((status == 137)); then
    # Exit 137 can also come from the client itself (for example OOM kill inside docker exec).
    if ((elapsed >= seconds)); then
      echo "error: timed out after ${seconds} s (killed, exit 137)" >&2
    else
      echo "error: killed before ${seconds} s timeout (exit 137)" >&2
    fi
  fi
  return "${status}"
}
# The same, with the limit cut to what is left of the run budget; nothing runs once it is spent.
limited() {
  local seconds="$1" left
  shift
  left=$((RUN_DEADLINE - $(now)))
  if ((left <= 0)); then
    echo "error: the time budget of the run (${RUN_BUDGET_SECONDS} s) is spent" >&2
    return 124
  fi
  bounded $((seconds < left ? seconds : left)) "$@"
}
# The first line of an error from psql, pg_restore, docker or a client, without DETAIL or row content.
ERROR_LINE_RE='^((ERROR|FATAL|psql|pg_restore|createdb|dropdb|Error|error|timeout)[: ]|Cannot connect to the Docker daemon|(Got )?permission denied while trying to connect)'
# The error psql prints for a missing grant (two spaces after ERROR:, as psql writes it).
DENIED_RE='^ERROR:  permission denied for table '
error_line() {
  local line
  line="$(head -n 1 <<<"$1")"
  if [[ "${line}" =~ ${ERROR_LINE_RE} ]]; then
    printf '%s' "${line}"
  else
    printf '(output hidden)'
  fi
}
# The first error line of stderr alone, past warnings such as WARN[0000] of docker compose. Used for
# docker, psql, createdb and dropdb stderr; ERROR_LINE_RE keeps only known error prefixes so row
# content is not quoted.
stderr_error_line() {
  grep -m 1 -E "${ERROR_LINE_RE}" "${STDERR_FILE}" || printf '(output hidden)'
}
# First stderr line from psql, skipping only docker CLI's config-file warning.
# psql WARNING lines are kept so a warning before ERROR: still fails DENIED_RE.
psql_first_stderr_line() {
  grep -v '^WARNING: Error loading config file: ' "${STDERR_FILE}" | head -n 1 || true
}
psql_app() {
  limited 60 docker exec -i "${POSTGRES_CONTAINER}" psql -X -q -At -v ON_ERROR_STOP=1 \
    -U "${POSTGRES_USER}" "$@"
}
# As a monitoring role: the password from this stack's .env reaches docker through the environment
# (-e NAME without a value), not argv.
psql_role() {
  local role="$1" password="$2"
  shift 2
  PGPASSWORD="${password}" limited 60 docker exec -i -e PGPASSWORD "${POSTGRES_CONTAINER}" \
    psql -X -q -At -v ON_ERROR_STOP=1 -h "${POSTGRES_ADDRESS}" -U "${role}" -d "${POSTGRES_DB}" "$@"
}
promql() {
  limited 60 "${COMPOSE[@]}" exec -T prometheus promtool query instant http://localhost:9090 "$1"
}
# The value of a metric in a textfile of node-exporter, empty when absent.
textfile_metric() {
  local file="${TEXTFILE_DIR}/$1"
  [[ -f "${file}" ]] || return 0
  # The series carry the environment label of the backup script: name{environment="staging"} value.
  awk -v name="$2" '{ split($1, series, "{") } series[1] == name { printf "%d", $2 }' "${file}"
}
age() {
  local seconds="$1"
  printf '%dh %02dm' $((seconds / 3600)) $((seconds % 3600 / 60))
}

printf 'Monitoring acceptance, %s, deploy mode %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${DEPLOY_MODE}"

# The checks of the database need the postgres container of the application. Without it they fail
# with this reason and the other checks still run.
POSTGRES_PROBLEM="" POSTGRES_CONTAINER="" POSTGRES_ADDRESS=""
if ! out="$(limited 60 docker ps -q \
  --filter "label=com.docker.compose.project=${API_PROJECT}" \
  --filter "label=com.docker.compose.service=postgres" 2>"${STDERR_FILE}")"; then
  POSTGRES_PROBLEM="docker ps failed: $(stderr_error_line)"
elif [[ -z "${out}" || "${out}" == *$'\n'* ]]; then
  POSTGRES_PROBLEM="expected one running postgres container of project ${API_PROJECT}"
else
  POSTGRES_CONTAINER="${out}"
  # The monitoring roles connect over the application network, like Grafana and postgres-exporter:
  # loopback inside the postgres image is trust and would accept a wrong password.
  if ! out="$(limited 60 docker inspect -f \
    "{{with index .NetworkSettings.Networks \"${API_PROJECT}_default\"}}{{.IPAddress}}{{end}}" \
    "${POSTGRES_CONTAINER}" 2>"${STDERR_FILE}")"; then
    POSTGRES_PROBLEM="docker inspect of postgres failed: $(stderr_error_line)"
  elif [[ ! "${out}" =~ ^[0-9a-f.:]+$ ]]; then
    POSTGRES_PROBLEM="postgres has no address on network ${API_PROJECT}_default"
  else
    POSTGRES_ADDRESS="${out}"
  fi
fi
if [[ -n "${POSTGRES_PROBLEM}" ]]; then echo "postgres: ${POSTGRES_PROBLEM}"; fi

section "Stack ${COMPOSE_PROJECT}"
expected="" services=""
if ! expected="$(limited 60 "${COMPOSE[@]}" "${COMPOSE_FILES[@]}" --env-file "${ENV_FILE}" \
  config --services 2>"${STDERR_FILE}")"; then
  record FAIL "stack services" "docker compose config failed: $(stderr_error_line)"
elif ! services="$(limited 60 "${COMPOSE[@]}" ps -a --format '{{.Service}} {{.State}} {{.Health}}' \
  2>"${STDERR_FILE}")"; then
  record FAIL "stack services" "docker compose ps failed: $(stderr_error_line)"
else
  printf '%s\n' "${services}"
  problems=()
  while read -r service; do
    [[ -n "${service}" ]] || continue
    state="$(awk -v s="${service}" '$1 == s { print $2 " " $3; exit }' <<<"${services}")"
    case "${state}" in
      "running " | "running healthy") ;;
      "") problems+=("${service} missing") ;;
      *) problems+=("${service} ${state% }") ;;
    esac
  done <<<"${expected}"
  if ((${#problems[@]} > 0)); then
    record FAIL "stack services" "$(IFS=,; echo "${problems[*]}")"
  else
    record OK "stack services" "$(grep -c . <<<"${expected}") expected services running, healthchecks healthy"
  fi
fi

section "Prometheus targets"
# The names of down targets with their environment: "postgres (staging)". Parsed in bash: sed
# branch labels and other GNU-only syntax fail on macOS, and a failed parser must never read as
# "nothing is down".
down_targets() {
  local line job_re='job="([^"]+)"' environment_re='environment="([^"]+)"' name
  local names=()
  while IFS= read -r line; do
    [[ "${line}" == *"=> 0 @"* ]] || continue
    if [[ "${line}" =~ ${job_re} ]]; then name="${BASH_REMATCH[1]}"; else name="${line}"; fi
    if [[ "${line}" =~ ${environment_re} ]]; then name+=" (${BASH_REMATCH[1]})"; fi
    names+=("${name}")
  done <<<"$1"
  if ((${#names[@]} > 0)); then printf '%s\n' "${names[@]}" | sort -u | paste -sd, -; fi
}
if targets="$(promql 'up' 2>"${STDERR_FILE}")"; then
  printf '%s\n' "${targets}"
  down="$(down_targets "${targets}")"
  total="$(grep -cE '=> [01] @' <<<"${targets}" || true)"
  # With prod the four store jobs must be there and up: a prod target missing from the file_sd
  # lists would leave no series to be down.
  prod_problem=""
  if [[ -n "$(setting PROD_API_NETWORK)" ]]; then
    prod_query='up{environment="prod", job=~"postgres|redis|rabbitmq|rabbitmq-queues"}'
    if prod_targets="$(promql "${prod_query}" 2>"${STDERR_FILE}")"; then
      printf '%s\n' "${prod_targets}"
      prod_up="$(grep -cE '=> 1 @' <<<"${prod_targets}" || true)"
      prod_total="$(grep -cE '=> [01] @' <<<"${prod_targets}" || true)"
      if ((prod_total != 4 || prod_up != 4)); then
        prod_problem="prod stores: ${prod_up} of 4 up"
        prod_down="$(down_targets "${prod_targets}")"
        if [[ -n "${prod_down}" ]]; then prod_problem+=" (down: ${prod_down})"; fi
      fi
    else
      prod_problem="promtool failed for the prod stores: $(stderr_error_line)"
    fi
  fi
  if [[ "${total}" -eq 0 ]]; then
    record FAIL "prometheus targets" "query up returned nothing"
  elif [[ -n "${down}" ]]; then
    record FAIL "prometheus targets" "down: ${down}${prod_problem:+; ${prod_problem}}"
  elif [[ -n "${prod_problem}" ]]; then
    record FAIL "prometheus targets" "${prod_problem}"
  else
    record OK "prometheus targets" "${total} up"
  fi
else
  record FAIL "prometheus targets" "promtool failed: $(stderr_error_line)"
fi

section "Dashboard data (DoD: LLM latency, queue size, RPS)"
GRAFANA_DB_PASSWORD="$(setting GRAFANA_DB_PASSWORD)"
# The default time range of the dashboard (now-24h): OK means the panels show data as opened.
if [[ -n "${POSTGRES_PROBLEM}" ]]; then
  record FAIL "LLM latency (Grafana source)" "${POSTGRES_PROBLEM}"
elif llm="$(psql_role grafana_reader "${GRAFANA_DB_PASSWORD}" -F ' ' -c \
  "SELECT count(duration_ms),
          coalesce(round((percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) / 1000.0)::numeric, 1), 0),
          coalesce(round((percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) / 1000.0)::numeric, 1), 0)
     FROM run_actions WHERE tool = 'llm.call' AND started_at > now() - interval '24 hours'" 2>"${STDERR_FILE}")" \
  && [[ "${llm}" =~ ^([0-9]+)\ ([0-9.]+)\ ([0-9.]+)$ ]]; then
  calls="${BASH_REMATCH[1]}" p50="${BASH_REMATCH[2]}" p95="${BASH_REMATCH[3]}"
  echo "LLM calls, 24 h (as grafana_reader): ${calls}, p50 ${p50} s, p95 ${p95} s"
  if ((calls > 0)); then
    record OK "LLM latency (Grafana source)" "${calls} calls in 24 h, p95 ${p95} s"
  else
    record FAIL "LLM latency (Grafana source)" "no llm.call in 24 h: the panels are empty; run a review, then rerun"
  fi
else
  echo "LLM query as grafana_reader: $(stderr_error_line)"
  record FAIL "LLM latency (Grafana source)" "query as grafana_reader failed"
fi
# The queues of the review pipeline, as in the queue alerts (alerts.yml). The run checks staging,
# the environment the dashboard opens with: prod series carry environment="prod".
if queues="$(promql 'sum by (queue) (rabbitmq_detailed_queue_messages_ready{queue=~"review\\.run\\..+|review\\.publish", environment="staging"})' 2>"${STDERR_FILE}")"; then
  printf 'Ready messages in the review queues:\n%s\n' "${queues}"
  if grep -q 'queue="review\.publish"' <<<"${queues}" && grep -q 'queue="review\.run\.' <<<"${queues}"; then
    record OK "queue size (RabbitMQ)" "$(grep -c 'queue=' <<<"${queues}") review queues reported"
  else
    record FAIL "queue size (RabbitMQ)" "no series for review.run.* and review.publish"
  fi
else
  record FAIL "queue size (RabbitMQ)" "promtool failed: $(stderr_error_line)"
fi
if [[ "${DEPLOY_MODE}" != edge ]]; then
  record SKIP "RPS (edge proxy)" "no edge proxy in deploy mode ${DEPLOY_MODE}"
# The selector of the RPS panels: per_host of Caddy puts requests with an unknown Host (scanners
# hitting the IP) into _other, which the dashboard does not show; environment="staging" as in the
# dashboard with its default environment.
elif rps="$(promql 'sum by (host) (rate(caddy_http_request_duration_seconds_count{host!="_other", environment="staging"}[5m]))' 2>"${STDERR_FILE}")"; then
  printf 'Requests per second by host (5m):\n%s\n' "${rps}"
  hosts="$(grep -c 'host=' <<<"${rps}" || true)"
  # Requests count only on the hosts of the application, as in ApiHigh5xxRate (alerts.yml): the
  # Grafana step of the workflow itself hits grafana.<domain> just before. LC_ALL=C: with a decimal
  # comma in LC_NUMERIC mawk would read 0.4 as 0.
  active="$(LC_ALL=C awk '
    match($0, /host="[^"]+"/) {
      host = substr($0, RSTART + 6, RLENGTH - 7)
      value = $0
      sub(/.*=> /, "", value)
      sub(/ @.*/, "", value)
      if (host ~ /^staging-(api|ui)\./ && value + 0 > 0) print host
    }' <<<"${rps}" | paste -sd, -)"
  if ((hosts == 0)); then
    record FAIL "RPS (edge proxy)" "no caddy_http_request_duration_seconds_count series of an application host"
  elif [[ -z "${active}" ]]; then
    record FAIL "RPS (edge proxy)" "no requests to staging-api or staging-ui in 5 min: check Caddy and blackbox probes, then rerun"
  else
    record OK "RPS (edge proxy)" "requests in 5 min on ${active}"
  fi
else
  record FAIL "RPS (edge proxy)" "promtool failed: $(stderr_error_line)"
fi

section "Monitoring roles cannot read trace bodies, reviews or diffs"
PG_EXPORTER_PASSWORD="$(setting PG_EXPORTER_PASSWORD)"
isolation=()
if [[ -n "${POSTGRES_PROBLEM}" ]]; then
  isolation+=("${POSTGRES_PROBLEM}")
else
  for role in grafana_reader metrics_exporter; do
    if [[ "${role}" == grafana_reader ]]; then password="${GRAFANA_DB_PASSWORD}"; else password="${PG_EXPORTER_PASSWORD}"; fi
    if out="$(psql_role "${role}" "${password}" -c 'SELECT count(run_id) FROM run_actions' 2>"${STDERR_FILE}")" \
      && [[ "${out}" =~ ^[0-9]+$ ]]; then
      echo "${role}: SELECT count(run_id) FROM run_actions -> ${out}"
    else
      echo "${role}: SELECT count(run_id) FROM run_actions -> $(stderr_error_line)"
      isolation+=("${role} cannot read its metadata columns")
    fi
    for query in "SELECT request FROM run_actions LIMIT 1" "SELECT review_body FROM runs LIMIT 1"; do
      # Denied only by the exit code and the error psql prints for a missing grant. stdout is
      # discarded so row content can never reach a variable or the public run log.
      if psql_role "${role}" "${password}" -c "${query}" >/dev/null 2>"${STDERR_FILE}"; then
        echo "${role}: ${query} -> NOT DENIED (output hidden)"
        isolation+=("${role}: ${query%% FROM*} readable")
      elif first_err="$(psql_first_stderr_line)" && [[ "${first_err}" =~ ${DENIED_RE} ]]; then
        echo "${role}: ${query} -> ${first_err}"
      else
        echo "${role}: ${query} -> $(stderr_error_line)"
        isolation+=("${role}: ${query%% FROM*} failed without permission denied")
      fi
    done
  done
fi
if ((${#isolation[@]} == 0)); then
  record OK "role isolation" "permission denied on run_actions.request and runs.review_body"
else
  record FAIL "role isolation" "$(IFS=';'; echo "${isolation[*]}")"
fi

section "PostgreSQL backups"
last_success="$(textfile_metric pg_backup.prom dmc_pg_backup_last_success_timestamp_seconds)"
last_size="$(textfile_metric pg_backup.prom dmc_pg_backup_last_size_bytes)"
# Dump names carry their UTC time (<db>-<UTC>.dump): the last name is the newest dump.
dumps="$(find "${BACKUP_DIR}" -maxdepth 1 -name "${POSTGRES_DB}-*.dump" -type f 2>/dev/null | sort || true)"
newest="$(tail -n 1 <<<"${dumps}")"
newest="${newest##*/}"
echo "backup dir: ${BACKUP_DIR}, dumps: $(grep -c . <<<"${dumps}" || true)"
echo "newest dump: ${newest:-none}"
if [[ -n "${last_success}" && -n "${newest}" ]]; then
  dump_age=$(($(now) - last_success))
  echo "last verified dump: $(age "${dump_age}") ago, ${last_size:-?} bytes"
  if ((dump_age <= DUMP_MAX_AGE_SECONDS)); then
    record OK "verified dump < 26 h" "$(age "${dump_age}") old, ${newest}"
  else
    record FAIL "verified dump < 26 h" "last verified dump is $(age "${dump_age}") old"
  fi
else
  record FAIL "verified dump < 26 h" "no dump in the backup dir or no metric dmc_pg_backup_last_success_timestamp_seconds"
fi
if [[ -n "${OFFSITE_BUCKET}" ]]; then
  offsite_success="$(textfile_metric pg_backup_offsite.prom dmc_pg_backup_offsite_last_success_timestamp_seconds)"
  if [[ -n "${offsite_success}" ]] && (($(now) - offsite_success <= OFFSITE_MAX_AGE_SECONDS)); then
    record OK "off-host copy (R2) < 3 h" "$(age $(($(now) - offsite_success))) ago"
  elif [[ -n "${offsite_success}" ]]; then
    record FAIL "off-host copy (R2) < 3 h" "last successful copy $(age $(($(now) - offsite_success))) ago"
  else
    record FAIL "off-host copy (R2) < 3 h" "no successful copy yet"
  fi
else
  record FAIL "off-host copy (R2) < 3 h" "BACKUP_S3_* are not set: dumps stay on the VPS only"
fi

section "Restore drill: newest dump into the scratch database ${DRILL_DB} (MONITORING.md §9, restore, step 1)"
# --force: a session left by a cancelled run would otherwise keep the database. Outside the run
# budget: the scratch database must not stay because the budget is spent.
drop_drill() {
  bounded 60 docker exec "${POSTGRES_CONTAINER}" dropdb -U "${POSTGRES_USER}" --force --if-exists "${DRILL_DB}"
}
if [[ -n "${POSTGRES_PROBLEM}" ]]; then
  record FAIL "restore drill" "${POSTGRES_PROBLEM}"
  record SKIP "scratch db cleanup" "no drill"
elif [[ -n "${newest}" ]]; then
  dump="${BACKUP_DIR}/${newest}"
  restore_error=""
  DRILL_STARTED=1
  if ! drop_drill >/dev/null 2>"${STDERR_FILE}"; then
    restore_error="dropdb of a previous drill failed: $(stderr_error_line)"
  elif ! limited 60 docker exec "${POSTGRES_CONTAINER}" createdb -U "${POSTGRES_USER}" -O "${POSTGRES_USER}" "${DRILL_DB}" >/dev/null 2>"${STDERR_FILE}"; then
    restore_error="createdb failed: $(stderr_error_line)"
  elif ! limited 300 docker exec -i "${POSTGRES_CONTAINER}" pg_restore -U "${POSTGRES_USER}" -d "${DRILL_DB}" \
    --no-owner --role="${POSTGRES_USER}" --exit-on-error --single-transaction <"${dump}" >/dev/null 2>"${STDERR_FILE}"; then
    # Only the error line: its DETAIL may quote a row of the dump.
    restore_error="pg_restore of ${newest} failed: $(grep -m 1 -E '^(pg_restore: )?error:' "${STDERR_FILE}" || echo '(output hidden)')"
  fi
  if [[ -n "${restore_error}" ]]; then
    echo "${restore_error}"
    record FAIL "restore drill" "${restore_error}"
  else
    restored_rev="" restored_rev_err="" live_rev="" tables="" tables_err="" runs="" runs_err=""
    if ! restored_rev="$(psql_app -d "${DRILL_DB}" -c 'SELECT version_num FROM alembic_version' 2>"${STDERR_FILE}")"; then
      restored_rev_err="$(stderr_error_line)"
    fi
    live_rev="$(psql_app -d "${POSTGRES_DB}" -c 'SELECT version_num FROM alembic_version' 2>"${STDERR_FILE}")" || true
    if ! tables="$(psql_app -d "${DRILL_DB}" -c "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'" 2>"${STDERR_FILE}")"; then
      tables_err="$(stderr_error_line)"
    fi
    if ! runs="$(psql_app -d "${DRILL_DB}" -c 'SELECT count(*) FROM runs' 2>"${STDERR_FILE}")"; then
      runs_err="$(stderr_error_line)"
    fi
    revision='^[0-9a-z_]+$'
    if [[ ! "${live_rev}" =~ ${revision} ]]; then live_rev=""; fi
    if [[ "${restored_rev}" =~ ${revision} && "${tables}" =~ ^[0-9]+$ && "${tables}" -gt 0 && "${runs}" =~ ^[0-9]+$ ]]; then
      echo "restored: revision ${restored_rev}, ${tables} tables, ${runs} runs; live revision ${live_rev:-unknown}"
      note=""
      if [[ -z "${live_rev}" ]]; then
        note=" (live revision unknown)"
      elif [[ "${restored_rev}" != "${live_rev}" ]]; then
        note=" (live is ${live_rev}: migrated after the dump)"
      fi
      record OK "restore drill" "${newest} -> revision ${restored_rev}${note}, ${tables} tables, ${runs} runs"
    else
      echo "restored database: revision ${restored_rev_err:-$(error_line "${restored_rev}")}, tables ${tables_err:-$(error_line "${tables}")}, runs ${runs_err:-$(error_line "${runs}")}"
      record FAIL "restore drill" "restored database has no alembic revision, tables or runs"
    fi
  fi
  left="" cleanup_err=""
  if ! drop_drill >/dev/null 2>"${STDERR_FILE}"; then
    cleanup_err="$(stderr_error_line)"
  elif ! left="$(bounded 60 docker exec -i "${POSTGRES_CONTAINER}" psql -X -q -At -v ON_ERROR_STOP=1 \
    -U "${POSTGRES_USER}" -d postgres -c "SELECT count(*) FROM pg_database WHERE datname = '${DRILL_DB}'" 2>"${STDERR_FILE}")"; then
    cleanup_err="$(stderr_error_line)"
  fi
  if [[ -z "${cleanup_err}" && "${left}" == 0 ]]; then
    DRILL_STARTED=""
    echo "scratch database ${DRILL_DB} dropped"
    record OK "scratch db cleanup" "${DRILL_DB} dropped, absent from pg_database"
  else
    echo "scratch database ${DRILL_DB} was not dropped: ${cleanup_err:-$(error_line "${left}")}"
    record FAIL "scratch db cleanup" "${DRILL_DB} is left on the host: dropdb --force ${DRILL_DB}"
  fi
else
  record FAIL "restore drill" "no dump to restore"
  record SKIP "scratch db cleanup" "no drill"
fi

section "Test alert to the team chat"
# Requests to the Telegram API (Alertmanager notify/metrics.go): notifications_total counts attempts
# before the request and failed_total only after all retries, so neither shows a delivery. Prints
# "<requests> <failed requests>"; a failed read returns non-zero instead of zeros.
telegram_requests() {
  local metrics
  metrics="$(limited 30 "${COMPOSE[@]}" exec -T alertmanager wget -qO- http://localhost:9093/metrics 2>"${STDERR_FILE}")" || return 1
  awk '
    index($0, "alertmanager_notification_requests_total{integration=\"telegram\"") == 1 { total += $2 }
    index($0, "alertmanager_notification_requests_failed_total{integration=\"telegram\"") == 1 { failed += $2 }
    END { printf "%d %d", total, failed }
  ' <<<"${metrics}"
}
if [[ "${SEND_TEST_ALERT}" != 1 ]]; then
  record SKIP "test alert" "SEND_TEST_ALERT is not 1"
elif ! grep -q 'telegram_configs' "${MONITORING_DIR}/alertmanager/alertmanager.yml" 2>/dev/null; then
  record FAIL "test alert" "Telegram is not configured (ALERT_TELEGRAM_BOT_TOKEN, ALERT_TELEGRAM_CHAT_ID)"
elif (($(now) >= RUN_DEADLINE)); then
  record FAIL "test alert" "the time budget of the run (${RUN_BUDGET_SECONDS} s) is spent"
elif ! before="$(telegram_requests)"; then
  if (($(now) >= RUN_DEADLINE)); then
    record FAIL "test alert" "the time budget of the run (${RUN_BUDGET_SECONDS} s) is spent"
  else
    record FAIL "test alert" "cannot read the metrics of Alertmanager"
  fi
else
  read -r total_before failed_before <<<"${before}"
  # kind=event: the receiver without RESOLVED, so the chat gets one message. run_id makes it a new
  # alert: with the labels of a previous run it would only refresh that one and send nothing.
  # Without an end time Alertmanager resolves it after resolve_timeout (5 min). Values in double
  # quotes: the matcher parser of amtool rejects spaces and ':' in bare values.
  if ! limited 60 "${COMPOSE[@]}" exec -T alertmanager amtool alert add MonitoringAcceptanceTest \
    severity=info kind=event environment=staging "run_id=${RUN_ID}" \
    "--annotation=summary=\"Test alert of the monitoring acceptance run, no action needed\"" \
    "--annotation=description=\"${RUN_URL}\"" \
    --alertmanager.url=http://localhost:9093 >/dev/null 2>"${STDERR_FILE}"; then
    record FAIL "test alert" "amtool alert add failed: $(stderr_error_line)"
  else
    echo "alert MonitoringAcceptanceTest (run_id ${RUN_ID}) sent to Alertmanager, waiting for Telegram"
    started=$(now)
    deadline=$((started + ALERT_DELIVERY_TIMEOUT_SECONDS))
    budget_capped=0
    if ((deadline >= RUN_DEADLINE)); then
      deadline="${RUN_DEADLINE}"
      budget_capped=1
    fi
    total="${total_before}" failed="${failed_before}" reads_ok=0 reads_failed=0
    while :; do
      if (($(now) >= RUN_DEADLINE)); then break; fi
      # One line per read: the SSH session of the workflow sends no keepalive, and a quiet
      # connection could be dropped during the wait.
      if current="$(telegram_requests)"; then
        reads_ok=$((reads_ok + 1))
        read -r total failed <<<"${current}"
        echo "read $((reads_ok + reads_failed)): telegram requests +$((total - total_before)), failed +$((failed - failed_before))"
        # A failed first request with a successful retry is a delivery.
        if (((total - total_before) - (failed - failed_before) > 0)); then break; fi
      else
        reads_failed=$((reads_failed + 1))
        echo "read $((reads_ok + reads_failed)): cannot read the metrics of Alertmanager"
      fi
      (($(now) < deadline)) || break
      sleep "${ALERT_POLL_SECONDS}"
    done
    elapsed=$(($(now) - started))
    echo "telegram requests: ${total_before} -> ${total}, failed ${failed_before} -> ${failed}, unreadable metric reads ${reads_failed}"
    # The counters cover every notification to Telegram, not only this alert (docs/MONITORING.md §10).
    if (((total - total_before) - (failed - failed_before) > 0)); then
      record OK "test alert" "a notification to Telegram was accepted after the test alert"
    elif ((failed > failed_before)); then
      record FAIL "test alert" "every request to Telegram failed (token, chat id, network): docker compose logs alertmanager"
    elif ((budget_capped && $(now) >= RUN_DEADLINE)); then
      if ((reads_ok == 0)); then
        record FAIL "test alert" "the time budget of the run (${RUN_BUDGET_SECONDS} s) is spent (test alert sent; ${reads_failed} unreadable metric reads)"
      else
        record FAIL "test alert" "no request to Telegram before the time budget of the run (${RUN_BUDGET_SECONDS} s) is spent (${elapsed} s)"
      fi
    elif ((reads_ok == 0)); then
      record FAIL "test alert" "cannot read the metrics of Alertmanager during the wait (${reads_failed} reads)"
    else
      record FAIL "test alert" "no request to Telegram within ${elapsed} s"
    fi
  fi
fi

section "Summary"
printf '%s\n' "${RESULTS[@]}"
if ((${#FAILED[@]} > 0)); then
  printf '\nfailed: %s\n' "$(IFS=,; echo "${FAILED[*]}")"
  exit 1
fi
printf '\nall checks passed\n'
