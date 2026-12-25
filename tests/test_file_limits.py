"""File-level input limits and blob-cache isolation (INC §7.2, §7.5.1, §7.5.3; #314 Part 1)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import UUID

import pytest

from app.modules.reviews.application.check_runs import RunProviderCheckpoint
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.get_run_file_lines import BlobCacheKey, BlobCacheStatus
from app.modules.reviews.application.process_run import (
    ReviewRunProcessor,
    RunDiffInput,
    RunVcsInput,
)
from app.modules.reviews.application.prompt_builder import FileStatus, PullRequestMeta
from app.modules.reviews.application.vcs_diff import (
    GIT_EMPTY_BLOB_SHA,
    BlobTooLargeError,
    FetchVcsReviewInput,
    OmissionReason,
    PullRequestLocator,
    VcsFile,
    VcsPullRequest,
    is_binary_content,
    is_generated_path,
)
from app.modules.reviews.infrastructure.blob_cache import InMemoryBlobCache
from tests.installation_onboarding_fakes import provider_checkpoint

_RUN_ID = UUID("11111111-1111-4111-8111-111111111111")
_CODE_CHANGE_ID = UUID("22222222-2222-4222-8222-222222222222")
_REPOSITORY_ID = UUID("33333333-3333-4333-8333-333333333333")
_HEAD = "a" * 40
_BASE = "b" * 40
_LOCATOR = PullRequestLocator(17, "octo/repo", 7)


def _vcs_file(
    filename: str,
    status: FileStatus = "modified",
    *,
    blob_sha: str | None = None,
    previous_filename: str | None = None,
    additions: int = 0,
    deletions: int = 0,
    changes: int = 0,
    patch: str | None = None,
    size: int | None = None,
    omission_reason: OmissionReason | None = None,
    git_mode: str | None = None,
    unknown_line_counts: bool = False,
) -> VcsFile:
    return VcsFile(
        filename=filename,
        status=status,
        blob_sha=blob_sha,
        previous_filename=previous_filename,
        additions=additions,
        deletions=deletions,
        changes=changes,
        patch=patch,
        size=size,
        omission_reason=omission_reason,
        git_mode=git_mode,
        unknown_line_counts=unknown_line_counts,
    )


def _pull_request() -> VcsPullRequest:
    return VcsPullRequest(
        locator=_LOCATOR,
        head_sha=_HEAD,
        base_sha=_BASE,
        meta=PullRequestMeta(
            title="File limits",
            description=None,
            author="octo",
            source_branch="feature",
            target_branch="main",
            labels=(),
            files_changed=1,
            lines_added=1,
            lines_removed=0,
            is_draft=False,
            is_fork=False,
        ),
    )


@dataclass
class _FakeVcsProvider:
    files: tuple[VcsFile, ...]
    blobs: dict[str, bytes | Exception] = field(default_factory=dict)
    fetched_blobs: list[str] = field(default_factory=list)

    async def get_pull_request(
        self, locator: PullRequestLocator, *, checkpoint: RunProviderCheckpoint
    ) -> VcsPullRequest:
        await checkpoint()
        return _pull_request()

    async def get_diff(
        self, pull_request: VcsPullRequest, *, checkpoint: RunProviderCheckpoint
    ) -> tuple[VcsFile, ...]:
        await checkpoint()
        return self.files

    async def get_blob(
        self, locator: PullRequestLocator, blob_sha: str, *, checkpoint: RunProviderCheckpoint
    ) -> bytes:
        await checkpoint()
        self.fetched_blobs.append(blob_sha)
        result = self.blobs[blob_sha]
        if isinstance(result, Exception):
            raise result
        return result


def _fetch(
    files: tuple[VcsFile, ...], *, blobs: dict[str, bytes | Exception] | None = None
) -> tuple[Any, _FakeVcsProvider]:
    provider = _FakeVcsProvider(files=files, blobs=blobs or {})
    fetched = asyncio.run(
        FetchVcsReviewInput(provider, checkpoint=provider_checkpoint, run_id=_RUN_ID).execute(
            _LOCATOR, expected_head_sha=_HEAD, expected_base_sha=_BASE
        )
    )
    return fetched, provider


def _added_patch(line_count: int, *, line_body: str = "x") -> str:
    """Build a valid unified diff patch with exactly ``line_count`` LF lines."""
    body_lines = line_count - 1
    assert body_lines >= 1
    header = f"@@ -0,0 +1,{body_lines} @@"
    return "\n".join([header, *(f"+{line_body}" for _ in range(body_lines))])


def test_patch_at_20000_lines_is_kept_and_20001_lines_is_omitted_as_too_large() -> None:
    at_limit = _vcs_file(
        "src/at_limit.py",
        "modified",
        patch=_added_patch(20_000),
        additions=19_999,
        deletions=1,
        changes=20_000,
    )
    over_lines = _vcs_file(
        "src/over_patch_lines.py",
        "added",
        patch=_added_patch(20_001),
        additions=20_000,
        changes=20_000,
    )
    over_changes = _vcs_file(
        "src/over_changes.py",
        "modified",
        patch="@@ -1,1 +1,1 @@\n-a\n+b",
        additions=20_001,
        changes=20_001,
    )

    fetched, _ = _fetch((at_limit, over_lines, over_changes))

    assert [item.path for item in fetched.changed_files] == ["src/at_limit.py"]
    assert [(item.file.filename, item.reason) for item in fetched.omissions] == [
        ("src/over_patch_lines.py", OmissionReason.TOO_LARGE),
        ("src/over_changes.py", OmissionReason.TOO_LARGE),
    ]


def test_patch_at_1_mib_is_kept_and_over_1_mib_utf8_is_omitted_as_too_large() -> None:
    header = "@@ -0,0 +1,1 @@\n+"
    header_bytes = len(header.encode("utf-8"))
    at_limit_patch = header + ("a" * (1_048_576 - header_bytes))
    assert len(at_limit_patch.encode("utf-8")) == 1_048_576
    # Multibyte UTF-8 characters push the byte length past 1 MiB even with fewer chars.
    over_limit_patch = header + ("a" * (1_048_576 - header_bytes - 1)) + "я"
    assert len(over_limit_patch.encode("utf-8")) == 1_048_577

    at_limit = _vcs_file("src/at_1mib.txt", "added", patch=at_limit_patch, additions=1, changes=1)
    over_limit = _vcs_file(
        "src/over_1mib.txt", "added", patch=over_limit_patch, additions=1, changes=1
    )

    fetched, _ = _fetch((at_limit, over_limit))

    assert [item.path for item in fetched.changed_files] == ["src/at_1mib.txt"]
    assert [(item.file.filename, item.reason) for item in fetched.omissions] == [
        ("src/over_1mib.txt", OmissionReason.TOO_LARGE)
    ]


def test_blob_size_limit_1_mib_applies_to_metadata_fetched_blob_and_stream_cap() -> None:
    meta_at_limit = _vcs_file(
        "src/meta_exact.py",
        "added",
        patch="@@ -0,0 +1,1 @@\n+ok",
        additions=1,
        changes=1,
        size=1_048_576,
    )
    meta_over = _vcs_file(
        "src/meta_over.py",
        "added",
        patch="@@ -0,0 +1,1 @@\n+ok",
        additions=1,
        changes=1,
        size=1_048_577,
    )
    fetched_exact = _vcs_file("src/blob_exact.txt", "modified", patch=None, blob_sha="1" * 40)
    fetched_over = _vcs_file("src/blob_over.txt", "modified", patch=None, blob_sha="2" * 40)
    stream_capped = _vcs_file("src/blob_stream.txt", "modified", patch=None, blob_sha="3" * 40)

    fetched, provider = _fetch(
        (meta_at_limit, meta_over, fetched_exact, fetched_over, stream_capped),
        blobs={
            "1" * 40: b"a" * 1_048_576,
            "2" * 40: b"a" * 1_048_577,
            "3" * 40: BlobTooLargeError("exceeded 1 MiB"),
        },
    )

    assert [item.path for item in fetched.changed_files] == ["src/meta_exact.py"]
    assert [(item.file.filename, item.reason) for item in fetched.omissions] == [
        ("src/meta_over.py", OmissionReason.TOO_LARGE),
        ("src/blob_exact.txt", OmissionReason.MISSING_PATCH),
        ("src/blob_over.txt", OmissionReason.TOO_LARGE),
        ("src/blob_stream.txt", OmissionReason.TOO_LARGE),
    ]
    assert provider.fetched_blobs == ["1" * 40, "2" * 40, "3" * 40]


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("nul_in_first_8kib", b"a" * 8_191 + b"\x00"),
        ("png", b"\x89PNG\r\n\x1a\nrest"),
        ("jpeg", b"\xff\xd8\xff\xe0rest"),
        ("gif", b"GIF89a123"),
        ("pdf", b"%PDF-1.7\n%clean-utf8"),
        ("zip", b"PK\x03\x04rest"),
        ("elf", b"\x7fELFrest"),
    ],
)
def test_binary_content_triggers_binary_omission_by_nul_in_8kib_or_magic_bytes(
    name: str, payload: bytes
) -> None:
    assert is_binary_content(payload) is True
    sha = "4" * 40
    fetched, _ = _fetch(
        (_vcs_file(f"assets/{name}.dat", "modified", patch=None, blob_sha=sha),),
        blobs={sha: payload},
    )

    assert fetched.changed_files == ()
    assert [(item.file.filename, item.reason) for item in fetched.omissions] == [
        (f"assets/{name}.dat", OmissionReason.BINARY)
    ]


def test_nul_in_patch_is_binary_and_nul_past_8kib_is_not_magic_binary() -> None:
    assert is_binary_content(b"a" * 8_192 + b"\x00") is False
    nul_patch = _vcs_file("src/raw.bin", "modified", patch="@@ -1,1 +1,1 @@\n+\x00", changes=1)

    fetched, _ = _fetch((nul_patch,))

    assert fetched.changed_files == ()
    assert [(item.file.filename, item.reason) for item in fetched.omissions] == [
        ("src/raw.bin", OmissionReason.BINARY)
    ]


@pytest.mark.parametrize(
    "path",
    [
        "package-lock.json",
        "web/pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
        "rust/Cargo.lock",
        "Gemfile.lock",
        "poetry.lock",
        "uv.lock",
        "Pipfile.lock",
        "composer.lock",
        "go.sum",
        "dist/bundle.js",
        "dist/nested/app.css",
        "src/components/__snapshots__/Button.test.tsx.snap",
        "db/migrations/20261014_model_snapshot.cs",
        "assets/app.min.js",
        "gen/service.pb.go",
    ],
)
def test_builtin_lock_and_generated_paths_are_omitted_without_blob_read(path: str) -> None:
    assert is_generated_path(path) is True
    fetched, provider = _fetch((_vcs_file(path, "modified", patch=None, blob_sha="5" * 40),))

    assert fetched.changed_files == ()
    assert [(item.file.filename, item.reason) for item in fetched.omissions] == [
        (path, OmissionReason.GENERATED)
    ]
    assert provider.fetched_blobs == []


@pytest.mark.parametrize(
    "path",
    [
        "src/dist/app.ts",
        "alembic/versions/20261128_0071_drop_column.py",
        "db/migrations/0002_alter_users.sql",
        "src/app.js",
        "src/service.go",
        "src/file.snap",
    ],
)
def test_handwritten_migrations_and_nested_dist_are_not_generated(path: str) -> None:
    assert is_generated_path(path) is False
    fetched, _ = _fetch(
        (_vcs_file(path, "modified", patch="@@ -1,1 +1,1 @@\n-old\n+new", changes=2),)
    )

    assert [item.path for item in fetched.changed_files] == [path]
    assert fetched.omissions == ()


def test_proven_empty_added_file_is_omitted_as_empty_file() -> None:
    empty = _vcs_file(
        "src/__init__.py",
        "added",
        patch=None,
        blob_sha=GIT_EMPTY_BLOB_SHA,
        size=0,
        git_mode="100644",
    )

    fetched, provider = _fetch((empty,))

    assert fetched.changed_files == ()
    assert [(item.file.filename, item.reason) for item in fetched.omissions] == [
        ("src/__init__.py", OmissionReason.EMPTY_FILE)
    ]
    assert provider.fetched_blobs == []


class _ProcessingUow:
    def __init__(self, repository: Any, cache: InMemoryBlobCache) -> None:
        self.repository = repository
        self.blob_cache = cache
        self.commits = 0

    async def __aenter__(self) -> _ProcessingUow:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


def test_store_vcs_blobs_skips_binary_omission_and_blocks_utf8_binary_magic_from_cache() -> None:
    """INC §7.5.3 AC43 gap 1: binary omissions are never re-fetched or cached."""
    stored = [
        DiffSnapshot(
            "assets/logo.pdf",
            None,
            blob_sha="1" * 40,
            omission_reason=OmissionReason.BINARY.value,
        ),
        DiffSnapshot("assets/disguised.pdf", "@@ -0,0 +1,1 @@\n+x", blob_sha="2" * 40),
        DiffSnapshot("assets/oversized.txt", "@@ -0,0 +1,1 @@\n+x", blob_sha="3" * 40),
        DiffSnapshot("assets/bad_utf8.txt", "@@ -0,0 +1,1 @@\n+x", blob_sha="4" * 40),
        DiffSnapshot("assets/late_nul.txt", "@@ -0,0 +1,1 @@\n+x", blob_sha="5" * 40),
        DiffSnapshot("src/good.py", "@@ -0,0 +1,1 @@\n+ok", blob_sha="6" * 40),
    ]
    fetched_shas: list[str] = []

    class _Provider:
        async def get_blob(
            self, locator: PullRequestLocator, sha: str, *, checkpoint: RunProviderCheckpoint
        ) -> bytes:
            await checkpoint()
            fetched_shas.append(sha)
            if sha == "2" * 40:
                return b"%PDF-1.7\n1 0 obj\n"
            if sha == "3" * 40:
                return b"a" * 1_048_577
            if sha == "4" * 40:
                return b"\xff\xfeinvalid"
            if sha == "5" * 40:
                return b"a" * 8_192 + b"\x00"
            return b"print('ok')\n"

    class _Repo:
        async def get_run_vcs_input(self, run_id: UUID) -> RunVcsInput:
            return RunVcsInput(_CODE_CHANGE_ID, _REPOSITORY_ID, _HEAD, _BASE, _LOCATOR)

        async def get_run_snapshots(self, run_id: UUID) -> list[DiffSnapshot]:
            return stored

    cache = InMemoryBlobCache()
    repo = _Repo()
    processor = ReviewRunProcessor(
        cast(Any, repo),
        None,
        blob_cache=cache,
        vcs_provider=cast(Any, _Provider()),
        uow_factory=lambda: _ProcessingUow(repo, cache),
    )

    assert asyncio.run(processor.execute(_RUN_ID)) is True
    assert fetched_shas == ["2" * 40, "3" * 40, "4" * 40, "5" * 40, "6" * 40]
    for blocked in ("1" * 40, "2" * 40, "3" * 40, "4" * 40, "5" * 40):
        assert asyncio.run(cache.get(BlobCacheKey(_REPOSITORY_ID, blocked))).status is (
            BlobCacheStatus.MISS
        )
    hit = asyncio.run(cache.get(BlobCacheKey(_REPOSITORY_ID, "6" * 40)))
    assert (hit.status, hit.content) == (BlobCacheStatus.HIT, "print('ok')\n")


def test_legacy_store_file_blobs_enforces_size_and_binary_guards_before_cache() -> None:
    """INC §7.5.3 AC43 gap 2: legacy <= v3 path filters omitted, oversized and binary blobs."""
    snapshots = [
        DiffSnapshot(
            "assets/omitted.bin",
            None,
            blob_sha="1" * 40,
            omission_reason=OmissionReason.BINARY.value,
        ),
        DiffSnapshot(
            "package-lock.json",
            None,
            blob_sha="2" * 40,
            omission_reason=OmissionReason.GENERATED.value,
        ),
        DiffSnapshot("assets/oversized.txt", "@@ -0,0 +1,1 @@\n+x", blob_sha="3" * 40),
        DiffSnapshot("assets/pdf_magic.txt", "@@ -0,0 +1,1 @@\n+x", blob_sha="4" * 40),
        DiffSnapshot("assets/nul_text.txt", "@@ -0,0 +1,1 @@\n+x", blob_sha="5" * 40),
        DiffSnapshot("assets/surrogate.txt", "@@ -0,0 +1,1 @@\n+x", blob_sha="6" * 40),
        DiffSnapshot("src/clean.py", "@@ -0,0 +1,1 @@\n+ok", blob_sha="7" * 40),
    ]
    fetched_paths: list[str] = []

    class _LegacyProvider:
        async def fetch_diff(self, *, code_change_id: UUID, head_sha: str) -> list[DiffSnapshot]:
            return snapshots

        async def fetch_file_content(
            self, *, code_change_id: UUID, head_sha: str, path: str
        ) -> str:
            fetched_paths.append(path)
            if path == "assets/oversized.txt":
                return "a" * 1_048_577
            if path == "assets/pdf_magic.txt":
                return "%PDF-1.7\n1 0 obj\n"
            if path == "assets/nul_text.txt":
                return "hello\x00world"
            if path == "assets/surrogate.txt":
                return "bad\ud800text"
            return "x = 1\n"

    class _LegacyRepo:
        async def get_run_diff_input(self, run_id: UUID) -> RunDiffInput:
            return RunDiffInput(_CODE_CHANGE_ID, _HEAD, _REPOSITORY_ID)

        async def get_run_snapshots(self, run_id: UUID) -> list[DiffSnapshot]:
            return snapshots

        async def store_diff_snapshots(
            self,
            run_id: UUID,
            code_change_id: UUID,
            head_sha: str,
            files: list[DiffSnapshot],
        ) -> list[DiffSnapshot]:
            return files

    cache = InMemoryBlobCache()
    repo = _LegacyRepo()
    processor = ReviewRunProcessor(
        cast(Any, repo),
        _LegacyProvider(),
        blob_cache=cache,
        uow_factory=lambda: _ProcessingUow(repo, cache),
    )

    assert asyncio.run(processor.execute(_RUN_ID)) is True
    assert fetched_paths == [
        "assets/oversized.txt",
        "assets/pdf_magic.txt",
        "assets/nul_text.txt",
        "assets/surrogate.txt",
        "src/clean.py",
    ]
    for blocked in ("1" * 40, "2" * 40, "3" * 40, "4" * 40, "5" * 40, "6" * 40):
        assert asyncio.run(cache.get(BlobCacheKey(_REPOSITORY_ID, blocked))).status is (
            BlobCacheStatus.MISS
        )
    hit = asyncio.run(cache.get(BlobCacheKey(_REPOSITORY_ID, "7" * 40)))
    assert (hit.status, hit.content) == (BlobCacheStatus.HIT, "x = 1\n")
