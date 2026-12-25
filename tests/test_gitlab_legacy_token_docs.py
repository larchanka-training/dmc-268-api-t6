"""Part 1 of #377: published docs do not treat a shared process token as GitLab access."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_LEGACY_NAMES = ("GITLAB_TOKEN", "GITLAB_BASE_URL")
# Only these published lines may name the legacy variables, and only as a denial.
# A denial phrase anywhere on a line is not enough: the rest of the line can
# put the shared token back.
_ALLOWED_LEGACY_LINES = frozenset(
    {
        (
            "docs/SECRETS.md",
            "Токен принадлежит connection, не процессу: process `GITLAB_TOKEN` и",
        ),
        (
            "docs/SECRETS.md",
            (
                "`GITLAB_BASE_URL` не включают runtime и не являются fallback "
                "authority. API admission"
            ),
        ),
        (
            ".env.example",
            "# also required: docs/SECRETS.md. Legacy GITLAB_TOKEN/BASE_URL supply no authority.",
        ),
    }
)
_KEYRING = "GITLAB_CREDENTIAL_KEYS"
_VARIABLES = (
    "GITLAB_ACTIVE_KEY_ID",
    "GITLAB_ALLOWED_ORIGINS",
    "GITLAB_PRIVATE_ORIGINS",
    "GITLAB_WEBHOOK_INTAKE_ENABLED",
)
_REFUSAL = 'RuntimeError("remove GitLab configuration and receipts explicitly before downgrade")'
_DROPPED = (
    "gitlab_connections",
    "gitlab_project_bindings",
    "gitlab_installation_external_id_seq",
)


def _section(path: Path, start: str, end: str) -> str:
    text = path.read_text(encoding="utf-8")
    begin = text.index(start)
    finish = text.index(end, begin + len(start))
    return text[begin:finish]


def _published_lines() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    docs = ROOT / "docs"
    for path in docs.rglob("*.md"):
        if "plans" in path.relative_to(docs).parts:
            continue
        relative = path.relative_to(ROOT).as_posix()
        for line in path.read_text(encoding="utf-8").splitlines():
            found.append((relative, line))
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    found.extend(("docker-compose.yml", line) for line in compose.splitlines())
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    found.extend((".env.example", line) for line in example.splitlines())
    return found


def test_shared_process_token_is_not_gitlab_access_or_origin() -> None:
    offenders = [
        f"{path}: {line.strip()}"
        for path, line in _published_lines()
        if any(name in line for name in _LEGACY_NAMES)
        and (path, line.strip()) not in _ALLOWED_LEGACY_LINES
    ]
    assert offenders == []


def test_pipeline_and_architecture_match_the_connection_token() -> None:
    pipeline = _section(
        ROOT / "docs" / "PIPELINE_SPEC.md",
        "**Сбои GitLab (`gitlab.publish_review`",
        "**Сбои Bitbucket Cloud",
    )
    architecture = _section(
        ROOT / "docs" / "BACKEND_ARCHITECTURE.md",
        "### Worker и очередь",
        "При старте worker объявляет топологию",
    )
    for text in (pipeline, architecture):
        assert "GITLAB_TOKEN" not in text
        assert "GITLAB_BASE_URL" not in text
        assert "instance_origin" in text
        assert "/api/v4" in text
        assert "`publishing`" in text
        assert "installation_revoked" in text
        assert "installation_unavailable" in text


def test_secrets_and_cicd_name_the_gitlab_keyring_and_variables() -> None:
    secrets = (ROOT / "docs" / "SECRETS.md").read_text(encoding="utf-8")
    bundle = _section(
        ROOT / "docs" / "SECRETS.md",
        "Секреты приложения.",
        "**Ограничение на значения:**",
    )
    variables = _section(
        ROOT / "docs" / "SECRETS.md",
        "\n3. Variables:",
        "\n4. Protection rules:",
    )
    summary = _section(
        ROOT / "docs" / "CICD.md",
        "## 6. Secrets и permissions",
        "## 7. Локальные команды CI",
    )
    for text in (bundle, variables, summary):
        assert _KEYRING in text
        for name in _VARIABLES:
            assert name in text
    assert "gitlab.env" in secrets


def test_staging_compose_comments_name_gitlab_env() -> None:
    text = (ROOT / "deploy" / "compose" / "staging.yml").read_text(encoding="utf-8")
    markers = (
        'command: ["python", "-m", "app.worker"]',
        'command: ["python", "-m", "app.webhook_worker"]',
    )
    for marker in markers:
        block = text[text.index(marker) : text.index("env_file:", text.index(marker))]
        comments = "\n".join(line for line in block.splitlines() if line.strip().startswith("#"))
        assert "gitlab.env" in comments


def test_env_example_key_recipe_does_not_print_a_key() -> None:
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    gitlab = _section(
        ROOT / ".env.example",
        "# Optional installed GitLab runtime",
        "# Bitbucket Cloud",
    )
    assert "openssl rand" not in example
    assert "does not print the key" in gitlab
    assert "docs/SECRETS.md" in gitlab


def test_downgrade_0042_names_the_refusal_and_dropped_objects() -> None:
    row = next(
        line
        for line in (ROOT / "docs" / "CICD.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("| `20261026_0042`")
    )
    assert _REFUSAL in row
    assert "включая revoked" in row
    assert "GitLab receipt" in row
    assert "webhook_events" in row
    assert "при пустой паре downgrade идёт дальше" in row
    assert "20261026_0042" in row
    for name in _DROPPED:
        assert name in row
