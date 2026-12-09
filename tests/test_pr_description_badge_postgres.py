"""The description-badge read against a migrated PostgreSQL (#455)."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.pr_description_badge import PrDescriptionBadgeTarget
from app.modules.reviews.application.repository_badge import BadgeRun
from app.modules.reviews.infrastructure.pr_description_badge_queries import (
    SqlAlchemyPrDescriptionBadgeTargets,
)
from app.modules.reviews.infrastructure.repository_badge_queries import (
    SqlAlchemyRepositoryBadgeQueries,
)
from tests.portal_postgres import (
    INSTALL_A,
    INSTALL_B,
    REPO_A,
    REPO_B,
    RUN_DONE,
    WS_A,
    Env,
    api,
    scalar,
)

pytest_plugins = ("tests.portal_postgres",)
pytestmark = pytest.mark.integration

PUBLIC = (
    f"UPDATE repositories SET private = false, private_observed_at = now(), "
    f"pr_description_badge = true WHERE id = '{REPO_A}'"
)


def _target(env: Env, *statements: str) -> PrDescriptionBadgeTarget | None:
    async def exercise() -> PrDescriptionBadgeTarget | None:
        engine = env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                for statement in statements:
                    await session.execute(text(statement))
            return await SqlAlchemyPrDescriptionBadgeTargets(factory).for_run(RUN_DONE)
        finally:
            await engine.dispose()

    return asyncio.run(exercise())


def _pull(env: Env, number: int, *statements: str) -> BadgeRun | None:
    async def exercise() -> BadgeRun | None:
        engine = env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                for statement in statements:
                    await session.execute(text(statement))
            return await SqlAlchemyRepositoryBadgeQueries(factory).latest_succeeded_pull_run(
                "octo/a", number
            )
        finally:
            await engine.dispose()

    return asyncio.run(exercise())


@pytest.mark.parametrize(
    "statements",
    [
        pytest.param((), id="flag-off-and-unknown-visibility"),
        pytest.param(
            (
                "UPDATE repositories SET pr_description_badge = false, private = false, "
                f"private_observed_at = now() WHERE id = '{REPO_A}'",
            ),
            id="flag-off-public-and-fresh",
        ),
        pytest.param(
            (f"UPDATE repositories SET pr_description_badge = true WHERE id = '{REPO_A}'",),
            id="flag-on-private-unknown",
        ),
        pytest.param(
            (
                "UPDATE repositories SET pr_description_badge = true, private = true, "
                f"private_observed_at = now() WHERE id = '{REPO_A}'",
            ),
            id="flag-on-private",
        ),
        pytest.param(
            (
                "UPDATE repositories SET pr_description_badge = true, private = false, "
                f"private_observed_at = now() - interval '73 hours' WHERE id = '{REPO_A}'",
            ),
            id="flag-on-stale",
        ),
        pytest.param(
            (
                PUBLIC,
                f"UPDATE repositories SET installation_available = false WHERE id = '{REPO_A}'",
            ),
            id="flag-on-unavailable",
        ),
    ],
)
def test_for_run_stays_quiet_unless_the_repository_is_confirmed_public(
    portal_env: Env, statements: tuple[str, ...]
) -> None:
    assert _target(portal_env, *statements) is None


def test_for_run_returns_the_pull_request_when_the_flag_and_visibility_agree(
    portal_env: Env,
) -> None:
    assert _target(portal_env, PUBLIC) == PrDescriptionBadgeTarget(17, "octo/a", 1)


def test_a_run_without_an_origin_is_not_a_target(portal_env: Env) -> None:
    cleared = f"UPDATE runs SET origin_provider_installation_id = NULL WHERE id = '{RUN_DONE}'"

    assert _target(portal_env, PUBLIC, cleared) is None


def test_a_foreign_origin_installation_is_not_a_target(portal_env: Env) -> None:
    foreign = (
        f"UPDATE runs SET origin_provider_installation_id = '{INSTALL_B}' WHERE id = '{RUN_DONE}'"
    )

    assert _target(portal_env, PUBLIC, foreign) is None


def test_a_renamed_repository_whose_old_name_is_still_live_is_not_a_target(
    portal_env: Env,
) -> None:
    old_name_still_live = (
        "UPDATE repositories SET full_name = 'octo/a', private = false, "
        f"private_observed_at = now() WHERE id = '{REPO_B}'"
    )

    assert _target(portal_env, PUBLIC, old_name_still_live) is None


def test_a_deleted_installation_is_not_a_target(portal_env: Env) -> None:
    deleted = f"UPDATE provider_installations SET deleted_at = now() WHERE id = '{INSTALL_A}'"

    assert _target(portal_env, PUBLIC, deleted) is None


def test_the_pull_badge_is_this_pull_request_not_another_repository(portal_env: Env) -> None:
    public = (
        "UPDATE repositories SET private = false, private_observed_at = now() "
        f"WHERE id = '{REPO_A}'"
    )

    this_pull = _pull(portal_env, 1, public)
    other_number = _pull(portal_env, 99, public)

    assert this_pull is not None
    assert this_pull.published_severities == ("medium",)
    assert other_number is None


def test_settings_api_stores_the_description_badge_and_defaults_it_off(portal_env: Env) -> None:
    url = f"/api/repos/{REPO_A}"
    with api(portal_env, AuthScope(42, (WS_A,))) as (client, factory):
        defaults = client.get(url).json()
        patched = client.patch(url, json={"prDescriptionBadge": True})
        stored = scalar(
            factory, "SELECT pr_description_badge FROM repositories WHERE id = :id", id=REPO_A
        )
        again = client.get(url).json()

    assert defaults["prDescriptionBadge"] is False
    assert patched.status_code == 200
    assert patched.json()["prDescriptionBadge"] is True
    assert again["prDescriptionBadge"] is True
    assert stored == (True,)
