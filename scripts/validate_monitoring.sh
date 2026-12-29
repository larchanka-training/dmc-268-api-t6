#!/usr/bin/env bash
# shellcheck source-path=SCRIPTDIR
# Static checks of the monitoring stack (deploy/monitoring, docs/MONITORING.md): the CI job
# monitoring-validate runs this script, and the same command works locally with Docker.
# Every tool comes from the image the host runs, read from deploy/monitoring/compose.yml.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
MONITORING=deploy/monitoring

# image_of <compose file of the monitoring dir> <image>: the pinned image line of that file.
image_of() {
  local images
  images="$(sed -n "s|^    image: \($2:.*\)$|\1|p" "${MONITORING}/$1")"
  if [[ -z "${images}" || "${images}" == *$'\n'* ]]; then
    echo "${MONITORING}/$1 must name exactly one $2 image" >&2
    return 1
  fi
  printf '%s' "${images}"
}
prometheus_image="$(image_of compose.yml prom/prometheus)"
alertmanager_image="$(image_of compose.yml prom/alertmanager)"
blackbox_image="$(image_of compose.yml prom/blackbox-exporter)"
tempo_image="$(image_of compose.yml grafana/tempo)"
relay_image="$(image_of compose.prod.yml nginx)"

tmp="$(mktemp -d)"
trap 'rm -rf "${tmp}"' EXIT
# The containers run as nobody: the rendered files must be readable by others.
chmod 755 "${tmp}"

echo "== promtool check config (prometheus.yml and rules)"
docker run --rm --entrypoint promtool -v "${PWD}/${MONITORING}/prometheus:/etc/prometheus:ro" \
  "${prometheus_image}" check config /etc/prometheus/prometheus.yml

echo "== promtool test rules"
docker run --rm --entrypoint promtool -v "${PWD}:/w:ro" -w /w \
  "${prometheus_image}" test rules tests/monitoring/alerts.test.yml

echo "== promtool test rules (queries of the status page)"
docker run --rm --entrypoint promtool -v "${PWD}:/w:ro" -w /w \
  "${prometheus_image}" test rules tests/monitoring/status.test.yml

echo "== amtool check-config (Telegram and no receiver)"
# shellcheck source=../deploy/monitoring/alertmanager-config.sh
source "${MONITORING}/alertmanager-config.sh"
for chat_id in -1001234567890 ""; do
  dir="${tmp}/alertmanager-${chat_id:-none}"
  mkdir -p "${dir}/secrets"
  cp -R "${MONITORING}/alertmanager/templates" "${dir}/"
  printf '123456:ci-placeholder' > "${dir}/secrets/telegram_bot_token"
  render_alertmanager_config "${dir}/alertmanager.yml" "${chat_id}"
  chmod -R a+rX "${dir}"
  docker run --rm --entrypoint amtool -v "${dir}:/etc/alertmanager:ro" \
    "${alertmanager_image}" check-config /etc/alertmanager/alertmanager.yml
done
docker run --rm --entrypoint amtool -v "${PWD}/${MONITORING}/alertmanager/templates:/t:ro" \
  "${alertmanager_image}" template render --template.glob='/t/*.tmpl' \
  --template.text='{{ template "dmc.telegram.message" . }}' >/dev/null

echo "== blackbox config check"
docker run --rm -v "${PWD}/${MONITORING}/blackbox:/etc/blackbox_exporter:ro" "${blackbox_image}" \
  --config.file=/etc/blackbox_exporter/blackbox.yml --config.check

echo "== tempo config check"
docker run --rm -v "${PWD}/${MONITORING}/tempo:/etc/tempo:ro" "${tempo_image}" \
  -config.file=/etc/tempo/tempo.yml -config.verify=true

echo "== docker compose config (edge and ports, with the off-host copy)"
for mode in edge ports; do
  API_NETWORK=ci_default GRAFANA_ADMIN_PASSWORD=ci GRAFANA_DB_PASSWORD=ci PG_EXPORTER_PASSWORD=ci \
    PG_BACKUP_PASSWORD=ci BACKUP_DIR=/var/backups/ci GRAFANA_ALIAS=grafana-staging \
    BACKUP_S3_ENDPOINT=https://ci.example.test BACKUP_S3_BUCKET=ci BACKUP_S3_ACCESS_KEY_ID=ci \
    BACKUP_S3_SECRET_ACCESS_KEY=ci BACKUP_ENCRYPTION_PASSWORD_OBSCURED=ci \
    docker compose -p dmc-268-monitoring -f "${MONITORING}/compose.yml" \
    -f "${MONITORING}/compose.${mode}.yml" -f "${MONITORING}/compose.offsite.yml" config -q
done

echo "== docker compose config (prod scrapers and backup)"
for mode in edge ports; do
  API_NETWORK=ci_default GRAFANA_ADMIN_PASSWORD=ci GRAFANA_DB_PASSWORD=ci PG_EXPORTER_PASSWORD=ci \
    PG_BACKUP_PASSWORD=ci BACKUP_DIR=/var/backups/ci GRAFANA_ALIAS=grafana-staging \
    PROD_API_NETWORK=ci_prod_default PROD_POSTGRES_DB=ci PROD_PG_EXPORTER_PASSWORD=ci \
    PROD_GRAFANA_DB_PASSWORD=ci PROD_PG_BACKUP_PASSWORD=ci PROD_BACKUP_DIR=/var/backups/ci-prod \
    docker compose -p dmc-268-monitoring -f "${MONITORING}/compose.yml" \
    -f "${MONITORING}/compose.${mode}.yml" -f "${MONITORING}/compose.prod.yml" config -q
done

echo "== docker compose config (prod backup with both off-host copies)"
for mode in edge ports; do
  API_NETWORK=ci_default GRAFANA_ADMIN_PASSWORD=ci GRAFANA_DB_PASSWORD=ci PG_EXPORTER_PASSWORD=ci \
    PG_BACKUP_PASSWORD=ci BACKUP_DIR=/var/backups/ci GRAFANA_ALIAS=grafana-staging \
    PROD_API_NETWORK=ci_prod_default PROD_POSTGRES_DB=ci PROD_PG_EXPORTER_PASSWORD=ci \
    PROD_GRAFANA_DB_PASSWORD=ci PROD_PG_BACKUP_PASSWORD=ci PROD_BACKUP_DIR=/var/backups/ci-prod \
    BACKUP_S3_ENDPOINT=https://ci.example.test BACKUP_S3_BUCKET=ci BACKUP_S3_ACCESS_KEY_ID=ci \
    BACKUP_S3_SECRET_ACCESS_KEY=ci BACKUP_ENCRYPTION_PASSWORD_OBSCURED=ci \
    docker compose -p dmc-268-monitoring -f "${MONITORING}/compose.yml" \
    -f "${MONITORING}/compose.${mode}.yml" -f "${MONITORING}/compose.prod.yml" \
    -f "${MONITORING}/compose.offsite.yml" -f "${MONITORING}/compose.offsite-prod.yml" config -q
done

echo "== nginx config check (prod relay)"
docker run --rm --entrypoint nginx -v "${PWD}/${MONITORING}/relay:/etc/nginx/relay:ro" \
  "${relay_image}" -t -c /etc/nginx/relay/nginx.conf

echo "== dashboards are JSON"
for dashboard in "${MONITORING}"/grafana/dashboards/*.json; do
  python3 -m json.tool "${dashboard}" >/dev/null
done

echo "monitoring configuration is valid"
