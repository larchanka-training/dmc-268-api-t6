"""Unit contracts for versioned prompt assets used by the deploy seed command."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from hashlib import sha256
from importlib.resources import files
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bootstrap.seed_prompts import PromptAsset, load_prompt_assets, seed_prompt_versions
from app.modules.reviews.application.policy_snapshot import PINNED_PROMPT_CHECKSUMS
from app.modules.reviews.infrastructure.models import PromptVersion
from tests.prompt_assets_fakes import _up_to
from tests.template_database import MigratedDatabase

pytest_plugins = ("tests.migrated_postgres",)

REPO_ROOT = Path(__file__).resolve().parents[1]
V3_SHA256 = "eb851e7fc2329eb7bdff015ec0fda945c46111ec5c884934ed6f6d6803883452"


def test_load_prompt_assets_preserves_full_file_and_checksum() -> None:
    prompts_dir = REPO_ROOT / "review" / "prompts"

    assets = load_prompt_assets(prompts_dir)

    # The loader reads the files by name, so v10 comes right after v1; the seed takes the highest
    # version whatever the order, so the list is compared sorted.
    assert sorted((asset.key, asset.version) for asset in assets) == [
        ("review.conventions", 1),
        ("review.conventions", 2),
        ("review.summary", 1),
        ("review.system", 1),
        ("review.system", 2),
        ("review.system", 3),
        ("review.system", 4),
        ("review.system", 5),
        ("review.system", 7),
        ("review.system", 8),
        ("review.system", 10),
        ("review.system", 11),
        ("review.verifier", 1),
        ("review.verifier", 2),
        ("review.verifier", 3),
    ]
    for asset in assets:
        expected_content = (prompts_dir / f"{asset.key}.v{asset.version}.md").read_text(
            encoding="utf-8"
        )
        assert asset.content == expected_content
        assert asset.checksum == sha256(expected_content.encode("utf-8")).hexdigest()


def test_pinned_checksums_match_files_and_golden_fixtures() -> None:
    prompts_dir = REPO_ROOT / "review" / "prompts"

    for key_ver, pinned_hash in PINNED_PROMPT_CHECKSUMS.items():
        key, ver = key_ver.split(":")
        file_path = prompts_dir / f"{key}.{ver}.md"
        assert file_path.exists(), f"Prompt file {file_path} must exist"
        actual_hash = sha256(file_path.read_bytes()).hexdigest()
        assert actual_hash == pinned_hash, (
            f"Checksum for {key_ver} must match {pinned_hash}, got {actual_hash}"
        )

    # Verify golden fixture matches system prompt v2
    system_v2_raw = (prompts_dir / "review.system.v2.md").read_text(encoding="utf-8")
    sample_fixture = (
        REPO_ROOT / "tests" / "fixtures" / "prompt_builder" / "sample.system.txt"
    ).read_text(encoding="utf-8")
    assert sample_fixture == system_v2_raw


def test_seeded_verifier_checksums_match_the_builder_reading() -> None:
    # A run pins the seeded checksum; VerifierPromptBuilder checks it against a text-mode
    # read of the packaged resource. A newline translation would surface only as
    # SNAPSHOT_INTEGRITY_ERROR once the verifier runs live.
    verifiers = [
        asset
        for asset in load_prompt_assets(REPO_ROOT / "review" / "prompts")
        if asset.key == "review.verifier"
    ]

    assert [(asset.version, asset.checksum) for asset in verifiers] == [
        (1, "e00128b211ca64c9a2dd2bb902ade9abf4a29f30c7ec9066501dc7694ddc5940"),
        (2, "1f676b4fea8477d77b83a106a6c62e78f67d19f71937d4a02093d11a9d276088"),
        (3, "f48d78070f37f8377fc94d9d1e2c2980575bd3c20546a9e30e8d89f61e42eaf6"),
    ]
    for asset in verifiers:
        resource = files("review.prompts").joinpath(f"review.verifier.v{asset.version}.md")
        builder_reading = resource.read_text(encoding="utf-8")
        assert sha256(builder_reading.encode("utf-8")).hexdigest() == asset.checksum


def test_the_change_summary_pin_is_the_seeded_checksum_and_the_packaged_bytes() -> None:
    # The change summary agent reads its packaged prompt and checks it against this pin.
    (summary,) = [
        asset
        for asset in load_prompt_assets(REPO_ROOT / "review" / "prompts")
        if asset.key == "review.summary"
    ]

    assert summary.version == 1
    assert summary.checksum == PINNED_PROMPT_CHECKSUMS["review.summary:v1"]
    packaged = files("review.prompts").joinpath("review.summary.v1.md").read_bytes()
    assert sha256(packaged).hexdigest() == summary.checksum


def test_load_prompt_assets_preserves_crlf_bytes_and_checksum(tmp_path: Path) -> None:
    source_bytes = b"---\r\nkey: review.system\r\nversion: 1\r\n---\r\nPrompt\r\n"
    source_path = tmp_path / "review.system.v1.md"
    source_path.write_bytes(source_bytes)

    (asset,) = load_prompt_assets(tmp_path)

    assert asset.content == source_bytes.decode("utf-8")
    assert asset.content.encode("utf-8") == source_bytes
    assert asset.checksum == sha256(source_bytes).hexdigest()


def test_load_prompt_assets_rejects_filename_version_mismatch(tmp_path: Path) -> None:
    (tmp_path / "review.system.v2.md").write_text(
        "---\nkey: review.system\nversion: 1\n---\nPrompt\n", encoding="utf-8"
    )

    try:
        load_prompt_assets(tmp_path)
    except ValueError as error:
        assert "does not match frontmatter version" in str(error)
    else:
        raise AssertionError("expected a filename/frontmatter mismatch to be rejected")


@pytest.mark.integration
def test_first_seed_makes_the_newest_version_of_each_prompt_active(
    migrated_db: MigratedDatabase,
) -> None:
    database_url, schema = migrated_db.url, migrated_db.schema

    async def seed_and_read_active_versions() -> list[tuple[str, int]]:
        engine = create_async_engine(
            database_url,
            connect_args={"options": f"-csearch_path={schema}"},
        )
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with session_factory() as session:
                inserted = await seed_prompt_versions(
                    session, load_prompt_assets(REPO_ROOT / "review" / "prompts")
                )
                await session.commit()
                rows = await session.execute(
                    select(PromptVersion.key, PromptVersion.version)
                    .where(PromptVersion.is_active.is_(True))
                    .order_by(PromptVersion.key)
                )
                active_versions = [(key, version) for key, version in rows.tuples().all()]
                assert inserted == 15
                return active_versions
        finally:
            await engine.dispose()

    assert asyncio.run(seed_and_read_active_versions()) == [
        ("review.conventions", 2),
        ("review.summary", 1),
        ("review.system", 11),
        ("review.verifier", 3),
    ]


@pytest.mark.integration
def test_seeding_review_summary_into_a_seeded_database_leaves_the_other_rows_unchanged(
    migrated_db: MigratedDatabase,
) -> None:
    """#316 AC8: the deploy that adds ``review.summary`` inserts its row and nothing else."""
    database_url, schema = migrated_db.url, migrated_db.schema
    assets = load_prompt_assets(REPO_ROOT / "review" / "prompts")
    before_summary = tuple(asset for asset in assets if asset.key != "review.summary")
    every_column = select(
        PromptVersion.id,
        PromptVersion.key,
        PromptVersion.version,
        PromptVersion.content,
        PromptVersion.checksum,
        PromptVersion.is_active,
        PromptVersion.created_at,
    ).order_by(PromptVersion.key, PromptVersion.version)

    async def exercise() -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, before_summary) == len(before_summary)
            # Read persisted rows through a fresh session after each commit.
            async with factory() as session:
                before = [dict(row) for row in (await session.execute(every_column)).mappings()]
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, assets) == 1
            async with factory() as session:
                after = [dict(row) for row in (await session.execute(every_column)).mappings()]
            return before, after
        finally:
            await engine.dispose()

    before, after = asyncio.run(exercise())

    assert before
    assert [row for row in after if row["key"] != "review.summary"] == before
    assert [
        (row["key"], row["version"], row["is_active"])
        for row in after
        if row["key"] == "review.summary"
    ] == [("review.summary", 1, True)]


@pytest.mark.integration
def test_seed_activates_version_two_after_deactivating_version_one(
    migrated_db: MigratedDatabase,
) -> None:
    """PostgreSQL's partial unique index permits only one active version per key."""
    database_url, schema = migrated_db.url, migrated_db.schema
    version_one = PromptAsset(
        key="review.system",
        version=1,
        content="version one",
        checksum=sha256(b"version one").hexdigest(),
    )
    version_two = PromptAsset(
        key="review.system",
        version=2,
        content="version two",
        checksum=sha256(b"version two").hexdigest(),
    )

    async def seed_versions() -> list[tuple[int, bool]]:
        engine = create_async_engine(
            database_url,
            connect_args={"options": f"-csearch_path={schema}"},
        )
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with session_factory() as session:
                assert await seed_prompt_versions(session, (version_one,)) == 1
                await session.commit()

                assert await seed_prompt_versions(session, (version_two,)) == 1
                await session.commit()

                rows = await session.execute(
                    select(PromptVersion.version, PromptVersion.is_active).order_by(
                        PromptVersion.version
                    )
                )
                return list(rows.tuples().all())
        finally:
            await engine.dispose()

    assert asyncio.run(seed_versions()) == [(1, False), (2, True)]


@pytest.mark.integration
def test_full_seed_upgrades_v2_to_v3_once_and_preserves_old_content(
    migrated_db: MigratedDatabase,
) -> None:
    database_url, schema = migrated_db.url, migrated_db.schema
    # The v2 -> v3 upgrade as it ran before F2 packaged v4.
    assets = _up_to(load_prompt_assets(REPO_ROOT / "review/prompts"), 3)
    legacy_assets = tuple(
        asset for asset in assets if (asset.key, asset.version) != ("review.system", 3)
    )
    old_content = (REPO_ROOT / "tests/fixtures/prompt_builder/sample.system.txt").read_text()
    new_content = (REPO_ROOT / "tests/fixtures/prompt_builder/sample.system.v3.txt").read_text()

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, legacy_assets) == 8
            async with factory() as session:
                old = (
                    await session.scalars(
                        select(PromptVersion).where(
                            PromptVersion.key == "review.system", PromptVersion.is_active.is_(True)
                        )
                    )
                ).one()
                assert old.version == 2
                old_id = old.id
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, assets) == 1
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, assets) == 0
            # Read persisted rows through a fresh session, after both commits.
            async with factory() as session:
                rows = list((await session.scalars(select(PromptVersion))).all())
                assert len(rows) == 9
                active = [row for row in rows if row.key == "review.system" and row.is_active]
                assert len(active) == 1
                assert (active[0].version, active[0].content, active[0].checksum) == (
                    3,
                    new_content,
                    V3_SHA256,
                )
                old = (
                    await session.scalars(select(PromptVersion).where(PromptVersion.id == old_id))
                ).one()
                assert (old.version, old.content, old.checksum, old.is_active) == (
                    2,
                    old_content,
                    "9177e358c23d1a7cd8987cbf667cf8b705c2afb27eaf8b2237480e4531431d75",
                    False,
                )
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_seed_rejects_changed_v2_without_overwriting_its_persisted_content(
    migrated_db: MigratedDatabase,
) -> None:
    database_url, schema = migrated_db.url, migrated_db.schema
    assets = load_prompt_assets(REPO_ROOT / "review/prompts")
    old = next(asset for asset in assets if (asset.key, asset.version) == ("review.system", 2))
    tampered = replace(old, content="changed v2", checksum=sha256(b"changed v2").hexdigest())
    old_content = (REPO_ROOT / "tests/fixtures/prompt_builder/sample.system.txt").read_text()

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, assets) == 15
            with pytest.raises(ValueError, match=r"immutable prompt changed: review\.system\.v2"):
                async with factory.begin() as session:
                    await seed_prompt_versions(session, (tampered,))
            async with factory() as session:
                persisted = (
                    await session.scalars(
                        select(PromptVersion).where(
                            PromptVersion.key == "review.system", PromptVersion.version == 2
                        )
                    )
                ).one()
                assert (persisted.content, persisted.checksum, persisted.is_active) == (
                    old_content,
                    "9177e358c23d1a7cd8987cbf667cf8b705c2afb27eaf8b2237480e4531431d75",
                    False,
                )
                active = (
                    await session.scalars(
                        select(PromptVersion).where(
                            PromptVersion.key == "review.system", PromptVersion.is_active.is_(True)
                        )
                    )
                ).one()
                assert active.version == 11
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_full_seed_upgrades_v3_to_v4_once_and_preserves_v3(
    migrated_db: MigratedDatabase,
) -> None:
    """The F2 deploy: the bootstrap seed finds v3 active and the packaged v4 new."""
    database_url, schema = migrated_db.url, migrated_db.schema
    assets = load_prompt_assets(REPO_ROOT / "review/prompts")
    v3_content = (REPO_ROOT / "review/prompts/review.system.v3.md").read_text(encoding="utf-8")
    v4_content = (REPO_ROOT / "review/prompts/review.system.v4.md").read_text(encoding="utf-8")

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 3)) == 9
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 4)) == 1
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 4)) == 0
            async with factory() as session:
                rows = (
                    await session.scalars(
                        select(PromptVersion)
                        .where(PromptVersion.key == "review.system", PromptVersion.version >= 3)
                        .order_by(PromptVersion.version)
                    )
                ).all()
                assert [
                    (row.version, row.content, row.checksum, row.is_active) for row in rows
                ] == [
                    (3, v3_content, V3_SHA256, False),
                    (4, v4_content, PINNED_PROMPT_CHECKSUMS["review.system:v4"], True),
                ]
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_full_seed_upgrades_v4_to_v5_once_and_preserves_v4(
    migrated_db: MigratedDatabase,
) -> None:
    """The #144 deploy: the bootstrap seed finds v4 active and the packaged v5 new."""
    database_url, schema = migrated_db.url, migrated_db.schema
    assets = load_prompt_assets(REPO_ROOT / "review/prompts")
    v4_content = (REPO_ROOT / "review/prompts/review.system.v4.md").read_text(encoding="utf-8")
    v5_content = (REPO_ROOT / "review/prompts/review.system.v5.md").read_text(encoding="utf-8")

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 4)) == 10
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 5)) == 1
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 5)) == 0
            async with factory() as session:
                rows = (
                    await session.scalars(
                        select(PromptVersion)
                        .where(PromptVersion.key == "review.system", PromptVersion.version >= 4)
                        .order_by(PromptVersion.version)
                    )
                ).all()
                assert [
                    (row.version, row.content, row.checksum, row.is_active) for row in rows
                ] == [
                    (4, v4_content, PINNED_PROMPT_CHECKSUMS["review.system:v4"], False),
                    (5, v5_content, PINNED_PROMPT_CHECKSUMS["review.system:v5"], True),
                ]
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_seed_upgrades_v7_to_v8_once_and_preserves_v7(
    migrated_db: MigratedDatabase,
) -> None:
    """The #318 deploy: the bootstrap seed finds v7 active and the packaged v8 new.
    No v6 is packaged: its A/B drafts (#399) keep the number."""
    database_url, schema = migrated_db.url, migrated_db.schema
    assets = load_prompt_assets(REPO_ROOT / "review/prompts")
    v7_content = (REPO_ROOT / "review/prompts/review.system.v7.md").read_text(encoding="utf-8")
    v8_content = (REPO_ROOT / "review/prompts/review.system.v8.md").read_text(encoding="utf-8")

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 7)) == 12
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 8)) == 1
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 8)) == 0
            async with factory() as session:
                rows = (
                    await session.scalars(
                        select(PromptVersion)
                        .where(PromptVersion.key == "review.system", PromptVersion.version >= 7)
                        .order_by(PromptVersion.version)
                    )
                ).all()
                assert [
                    (row.version, row.content, row.checksum, row.is_active) for row in rows
                ] == [
                    (7, v7_content, PINNED_PROMPT_CHECKSUMS["review.system:v7"], False),
                    (8, v8_content, PINNED_PROMPT_CHECKSUMS["review.system:v8"], True),
                ]
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_full_seed_upgrades_v8_to_v10_once_and_preserves_v8(
    migrated_db: MigratedDatabase,
) -> None:
    """The #498 Part 4 deploy: the bootstrap seed finds v8 active and the packaged v10 new.
    The number between v8 and v10 is reserved by #608 / #362, as the A/B drafts of #399
    keep v6."""
    database_url, schema = migrated_db.url, migrated_db.schema
    assets = load_prompt_assets(REPO_ROOT / "review/prompts")
    v8_content = (REPO_ROOT / "review/prompts/review.system.v8.md").read_text(encoding="utf-8")
    v10_content = (REPO_ROOT / "review/prompts/review.system.v10.md").read_text(encoding="utf-8")

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 8)) == 13
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 10)) == 1
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 10)) == 0
            async with factory() as session:
                rows = (
                    await session.scalars(
                        select(PromptVersion)
                        .where(PromptVersion.key == "review.system", PromptVersion.version >= 8)
                        .order_by(PromptVersion.version)
                    )
                ).all()
                assert [
                    (row.version, row.content, row.checksum, row.is_active) for row in rows
                ] == [
                    (8, v8_content, PINNED_PROMPT_CHECKSUMS["review.system:v8"], False),
                    (10, v10_content, PINNED_PROMPT_CHECKSUMS["review.system:v10"], True),
                ]
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_full_seed_upgrades_v10_to_v11_once_and_preserves_v10(
    migrated_db: MigratedDatabase,
) -> None:
    """The #362 deploy: the bootstrap seed finds v10 active and the packaged v11 new."""
    database_url, schema = migrated_db.url, migrated_db.schema
    assets = load_prompt_assets(REPO_ROOT / "review/prompts")
    v10_content = (REPO_ROOT / "review/prompts/review.system.v10.md").read_text(encoding="utf-8")
    v11_content = (REPO_ROOT / "review/prompts/review.system.v11.md").read_text(encoding="utf-8")

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 10)) == 14
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, assets) == 1
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, assets) == 0
            async with factory() as session:
                rows = (
                    await session.scalars(
                        select(PromptVersion)
                        .where(PromptVersion.key == "review.system", PromptVersion.version >= 10)
                        .order_by(PromptVersion.version)
                    )
                ).all()
                assert [
                    (row.version, row.content, row.checksum, row.is_active) for row in rows
                ] == [
                    (10, v10_content, PINNED_PROMPT_CHECKSUMS["review.system:v10"], False),
                    (11, v11_content, PINNED_PROMPT_CHECKSUMS["review.system:v11"], True),
                ]
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_an_older_seed_after_v11_inserts_nothing_and_keeps_v11_active(
    migrated_db: MigratedDatabase,
) -> None:
    """A #498 Part 4 image (files up to v10), a #318 image (up to v8), a #498 Part 2 image
    (up to v7), a #144 image (up to v5), an F2 image (up to v4) or an F1 image (up to v3)
    seeding after #362 never demotes v11. So the rollback floor is the #362 image: an older
    image keeps v11 active and, not knowing v11, would send v11-pinned runs to the legacy
    path."""
    database_url, schema = migrated_db.url, migrated_db.schema
    assets = load_prompt_assets(REPO_ROOT / "review/prompts")

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, assets) == 15
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 10)) == 0
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 8)) == 0
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 7)) == 0
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 5)) == 0
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 4)) == 0
            async with factory.begin() as session:
                assert await seed_prompt_versions(session, _up_to(assets, 3)) == 0
            async with factory() as session:
                active = (
                    await session.scalars(
                        select(PromptVersion).where(
                            PromptVersion.key == "review.system", PromptVersion.is_active.is_(True)
                        )
                    )
                ).one()
                assert (active.version, active.checksum) == (
                    11,
                    PINNED_PROMPT_CHECKSUMS["review.system:v11"],
                )
        finally:
            await engine.dispose()

    asyncio.run(exercise())
