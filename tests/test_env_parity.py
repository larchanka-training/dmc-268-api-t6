"""Environment parity contracts (ui#66, part 2).

The local stack bootstraps the schema like staging, the prod UI host is one origin, the landing
hosts reach the staging landing and its docs, hosts without an upstream answer a stub instead of
a bare 502, and the staging stores are pinned by digest.

Text contracts over the compose files and the Caddyfile, in the manner of
test_deploy_staging_workflow.py: no Docker daemon and no Caddy binary are needed.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCAL_COMPOSE = REPO_ROOT / "docker-compose.yml"
STAGING_COMPOSE = REPO_ROOT / "deploy" / "compose" / "staging.yml"
CADDYFILE = REPO_ROOT / "deploy" / "edge" / "Caddyfile"

# Hosts whose service is not deployed yet: prod and the standalone webhook service.
# The landing hosts answer the stub until the UI repo's first landing rollout; "apex" is the bare
# <APP_DOMAIN>.
HOSTS_WITHOUT_UPSTREAM = (
    "api",
    "webhook",
    "staging-webhook",
    "ui",
    "staging",
    "staging-www",
    "apex",
    "www",
)
DEPLOYED_HOSTS = ("staging-api", "staging-ui", "grafana", "status", "staging-status")
# Upstreams of every host in route order, as in the route table of docs/CICD.md §8.2.
UPSTREAMS = {
    "staging-api": ["api-staging:8000"],
    # Grafana of the monitoring stack (docs/MONITORING.md), deployed by this repository.
    "grafana": ["grafana-staging:3000"],
    # Public status page of the monitoring stack (api#309): both names reach the one service, which
    # shows the staging section only on staging-status.
    "status": ["status-staging:8080"],
    "staging-status": ["status-staging:8080"],
    "api": ["api-prod:8000"],
    "staging-webhook": ["webhook-staging:8000"],
    "webhook": ["webhook-prod:8000"],
    "staging-ui": ["api-staging:8000", "ui-staging:8080"],
    "ui": ["api-prod:8000", "ui-prod:8080"],
    # Public landing and its user docs (ui#173) under /docs: static, no /api/*, no data.
    "staging": ["docs-staging:8080", "landing-staging:8080"],
    "staging-www": ["docs-staging:8080", "landing-staging:8080"],
    # EXCEPTION to "a prod host never proxies to staging": apex and www serve the staging landing
    # and docs until landing-prod and docs-prod exist. Justified and bounded in the "Заглушка"
    # paragraph of docs/CICD.md §8.2 (both static, no /api/* backend, no data, their links go to
    # staging-ui; temporary; never for api, ui or webhook). Do not copy this pattern to other prod
    # hosts.
    "apex": ["docs-staging:8080", "landing-staging:8080"],
    "www": ["docs-staging:8080", "landing-staging:8080"],
}
STORE_MAJORS = {"postgres": "17", "rabbitmq": "4", "redis": "8"}


def _service_block(compose: Path, name: str) -> str:
    text = compose.read_text(encoding="utf-8")
    match = re.search(rf"^  {name}:\n((?:    .*\n|\n)*)", text, re.MULTILINE)
    assert match is not None, f"service {name} is missing in {compose.name}"
    return match.group(1)


def _command(block: str) -> str:
    inline = re.search(r"^    command: (.+)$", block, re.MULTILINE)
    if inline is not None:
        return inline.group(1)
    listed = re.search(r"^    command:\n((?:      - .+\n)+)", block, re.MULTILINE)
    assert listed is not None, "command is missing"
    return " ".join(line.strip()[2:] for line in listed.group(1).splitlines())


def _healthcheck_test(block: str) -> list[str]:
    """Items of ``healthcheck.test``, written as an inline or as a block YAML list."""
    inline = re.search(r"^      test: \[(.+)\]$", block, re.MULTILINE)
    if inline is not None:
        return [item.strip().strip('"') for item in inline.group(1).split(",")]
    listed = re.search(r"^      test:\n((?:        - .+\n)+)", block, re.MULTILINE)
    assert listed is not None, "healthcheck test is missing"
    return [line.strip()[2:].strip().strip('"') for line in listed.group(1).splitlines()]


def _site(host: str) -> str:
    """Body of the site block that lists ``<host>.{$APP_DOMAIN}`` among its addresses.

    The apex (``"apex"`` or ``""``) is the bare ``{$APP_DOMAIN}``. A block may list several
    addresses, as in ``staging.{$APP_DOMAIN}, staging-www.{$APP_DOMAIN} {``.
    """
    wanted = "{$APP_DOMAIN}" if host in ("", "apex") else f"{host}.{{$APP_DOMAIN}}"
    for match in re.finditer(
        r"^([^#\s][^\n]*?) \{\n(.*?)^\}\n", CADDYFILE.read_text("utf-8"), re.M | re.S
    ):
        if wanted in [address.strip() for address in match.group(1).split(",")]:
            return match.group(2)
    raise AssertionError(f"site {host or 'apex'} is missing")


def test_local_bootstrap_migrates_and_seeds_like_staging() -> None:
    local = _service_block(LOCAL_COMPOSE, "bootstrap")
    staging = _service_block(STAGING_COMPOSE, "bootstrap")
    local_command = _command(local)
    staging_command = _command(staging)

    for command in (local_command, staging_command):
        assert "alembic upgrade head" in command
        assert "python -m app.bootstrap.seed_prompts" in command
        assert command.index("alembic upgrade head") < command.index(
            "python -m app.bootstrap.seed_prompts"
        )
    assert "python -m app.bootstrap.seed_demo" in local_command
    assert local_command.index("python -m app.bootstrap.seed_prompts") < local_command.index(
        "python -m app.bootstrap.seed_demo"
    )
    assert 'DEMO_SEED_ENABLED: "1"' in local
    assert "seed_demo" not in staging_command
    assert "DEMO_SEED_ENABLED" not in staging_command
    assert "DEMO_SEED_ENABLED" not in staging
    # One shot: a failed migration must stop the stack, not loop.
    assert re.search(r'^    restart: "no"$', local, re.MULTILINE)
    assert "ports:" not in local


@pytest.mark.parametrize("service", ["backend", "worker", "webhook-worker"])
def test_local_processes_start_only_after_a_completed_bootstrap(service: str) -> None:
    block = _service_block(LOCAL_COMPOSE, service)

    assert re.search(
        r"^      bootstrap:\n        condition: service_completed_successfully$",
        block,
        re.MULTILINE,
    ), f"{service} must wait for the migrations and the prompt seed"


def test_local_backend_waits_for_the_broker() -> None:
    block = _service_block(LOCAL_COMPOSE, "backend")

    assert re.search(r"^      rabbitmq:\n        condition: service_healthy$", block, re.MULTILINE)


@pytest.mark.parametrize("compose", [LOCAL_COMPOSE, STAGING_COMPOSE], ids=["local", "staging"])
def test_bootstrap_migrates_only_a_healthy_postgres(compose: Path) -> None:
    block = _service_block(compose, "bootstrap")

    # A started but not yet accepting server fails the migration, and with it the whole `up`.
    assert re.search(r"^      postgres:\n        condition: service_healthy$", block, re.MULTILINE)


def _rabbitmq_start_period(compose: Path) -> str | None:
    block = _service_block(compose, "rabbitmq")
    match = re.search(r"^      start_period: (\S+)$", block, re.MULTILINE)
    return None if match is None else match.group(1)


def test_local_broker_healthcheck_keeps_the_staging_start_period() -> None:
    local = _rabbitmq_start_period(LOCAL_COMPOSE)

    # Probes that fail while the broker boots do not count against the retries that backend
    # and the workers wait on; the local stack keeps the staging grace period.
    assert local is not None
    assert local == _rabbitmq_start_period(STAGING_COMPOSE)


@pytest.mark.parametrize("service", ["worker", "webhook-worker"])
def test_local_worker_healthcheck_reads_its_heartbeat(service: str) -> None:
    block = _service_block(LOCAL_COMPOSE, service)
    heartbeat = re.search(r"^      WORKER_HEARTBEAT_FILE: (\S+)$", block, re.MULTILINE)

    assert heartbeat is not None
    # A disabled healthcheck makes `docker compose up --wait` fail on Compose 2.33 and tells
    # nothing about the consumers; the image HEALTHCHECK polls :8000, which no worker serves.
    assert "disable: true" not in block
    assert _healthcheck_test(block) == [
        "CMD",
        "python",
        "-m",
        "app.common.infrastructure.heartbeat",
        heartbeat.group(1),
        "30",
    ]


def test_prod_ui_host_sends_api_paths_to_the_api_and_the_rest_to_the_ui() -> None:
    site = _site("ui")
    api_route = re.search(r"handle /api/\* \{\n(.*?)\n\t\}", site, re.DOTALL)
    fallback = re.search(r"handle \{\n(.*?)\n\t\}", site, re.DOTALL)

    assert api_route is not None and fallback is not None
    assert api_route.group(1).strip() == "reverse_proxy api-prod:8000"
    assert fallback.group(1).strip() == "reverse_proxy ui-prod:8080"
    assert api_route.start() < fallback.start()


@pytest.mark.parametrize(("host", "upstreams"), UPSTREAMS.items())
def test_host_proxies_only_to_its_own_environment(host: str, upstreams: list[str]) -> None:
    site = _site(host)

    # A prod or webhook host that proxied to staging would serve staging data under its name.
    assert re.findall(r"reverse_proxy (\S+)", site) == upstreams
    # A site-level respond would answer before any route.
    assert not re.search(r"^\trespond ", site, re.MULTILINE)


def test_status_hosts_proxy_only_the_page_and_answer_404_to_everything_else() -> None:
    site = _site("status")

    # One block for both names: the service picks the sections by the Host it is handed.
    assert _site("staging-status") == site
    assert re.search(r"^\timport hsts$", site, re.MULTILINE)
    # Only GET and HEAD of "/" go upstream: no path of Prometheus, Alertmanager or Grafana is
    # routed, whatever the upstream would answer to it.
    page = re.search(
        r"^\t@page \{\n\t\tpath /\n\t\tmethod GET HEAD\n\t\}\n\thandle @page \{\n(.*?)\n\t\}\n"
        r"\thandle \{\n\t\trespond 404\n\t\}\n$",
        site,
        re.M | re.S,
    )
    assert page is not None, site
    assert page.group(1).strip() == "reverse_proxy status-staging:8080"
    assert "not_deployed" not in site


def test_stub_answers_503_only_when_the_upstream_is_unreachable() -> None:
    caddyfile = CADDYFILE.read_text(encoding="utf-8")
    snippet = re.search(r"^\(not_deployed\) \{\n(.*?)^\}\n", caddyfile, re.M | re.S)

    assert snippet is not None
    # handle_errors runs when the proxy itself fails (no upstream: 502); a response of a running
    # upstream, 5xx included, passes through untouched. Site headers do not reach error routes,
    # so the stub sets HSTS itself.
    stub = re.search(
        r"^\thandle_errors 502 \{\n\t\timport hsts\n\t\trespond (.+) 503\n\t\}$",
        snippet.group(1),
        re.MULTILINE,
    )
    assert stub is not None
    # The stub also answers for a deployed service that is down: it must not send prod users
    # to staging.
    assert "staging" not in stub.group(1).lower()
    # ui.* has two upstreams: with ui-prod up and api-prod down, /api/* gets the stub while the
    # host itself answers, so the text names the service behind the address, not the host.
    assert stub.group(1) == '"The service behind this address is not running or is restarting."'


def test_proxy_errors_stay_in_the_log_next_to_handle_errors() -> None:
    # Once any site has handle_errors, Caddy logs proxy errors at debug level for every site of
    # the server: without this log the cause of a staging 502 is gone from the edge log. The
    # request metrics of the monitoring stack (docs/MONITORING.md) follow it.
    assert re.match(
        r"\{\n(?:\t#.*\n)*\tlog \w+ \{\n\t\tinclude http\.log\.error\n\t\tlevel DEBUG\n\t\}\n"
        r"(?:\t#.*\n)*\tmetrics \{\n\t\tper_host\n\t\}\n\}\n",
        CADDYFILE.read_text(encoding="utf-8"),
    ), "the global options block with the proxy error log must come first"


@pytest.mark.parametrize("host", HOSTS_WITHOUT_UPSTREAM)
def test_host_without_an_upstream_answers_the_stub(host: str) -> None:
    assert re.search(r"^\timport not_deployed$", _site(host), re.MULTILINE)


@pytest.mark.parametrize("host", DEPLOYED_HOSTS)
def test_deployed_host_keeps_the_plain_proxy_error(host: str) -> None:
    assert "not_deployed" not in _site(host)


@pytest.mark.parametrize("host", ["apex", "www", "staging", "staging-www"])
def test_landing_hosts_proxy_to_the_staging_landing_and_docs_without_api_or_redirect(
    host: str,
) -> None:
    site = _site(host)
    docs_route = re.search(r"^\t@docs path (.+)\n\thandle @docs \{\n(.*?)\n\t\}", site, re.M | re.S)
    fallback = re.search(r"^\thandle \{\n(.*?)\n\t\}", site, re.M | re.S)

    # The user docs (ui#173) are built with basePath /docs: /docs and /docs/* reach docs-staging
    # with the path unchanged (no handle_path), anything else (/docsx too) the landing.
    assert docs_route is not None and fallback is not None
    assert docs_route.group(1) == "/docs /docs/*"
    assert docs_route.group(2).strip() == "reverse_proxy docs-staging:8080"
    assert fallback.group(1).strip() == "reverse_proxy landing-staging:8080"
    # Static landing: no /api/* route, and no redirect to ui.* (the old apex behavior).
    assert "/api/" not in site
    assert not re.search(r"^\tredir ", site, re.MULTILINE)
    assert re.search(r"^\timport hsts$", site, re.MULTILINE)


def test_apex_and_www_share_one_block_and_staging_hosts_another() -> None:
    assert _site("apex") == _site("www")
    assert _site("staging") == _site("staging-www")
    assert _site("apex") != _site("ui")


def _store_pin(service: str) -> re.Match[str] | None:
    return re.search(
        rf"^    image: {service}:{STORE_MAJORS[service]}\.[\w.-]+@sha256:([0-9a-f]{{64}})$",
        _service_block(STAGING_COMPOSE, service),
        re.MULTILINE,
    )


@pytest.mark.parametrize("service", STORE_MAJORS)
def test_staging_store_is_pinned_by_digest(service: str) -> None:
    assert _store_pin(service) is not None, (
        f"{service} must be pinned as {service}:{STORE_MAJORS[service]}.<version>@sha256:<digest>"
    )


def test_staging_stores_have_distinct_digests() -> None:
    # A digest pasted under another image still looks like a pin. That a digest belongs to its
    # tag needs the registry: docker buildx imagetools inspect <image>:<tag> (docs/CICD.md §3).
    pins = [_store_pin(service) for service in STORE_MAJORS]

    assert all(pin is not None for pin in pins)
    assert len({pin.group(1) for pin in pins if pin is not None}) == len(STORE_MAJORS)


def test_local_compose_exposes_ui_proxy_and_env_example_quickstart_vars() -> None:
    ui_block = _service_block(LOCAL_COMPOSE, "ui")
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    assert "API_UPSTREAM: http://backend:8000" in ui_block
    assert '"127.0.0.1:${UI_PORT:-8080}:8080"' in ui_block
    assert re.search(
        r"^      backend:\n        condition: service_healthy$",
        ui_block,
        re.MULTILINE,
    )
    assert "UI_PORT=8080" in env_example
    assert "DEMO_SEED_GITHUB_USER_ID=" in env_example
