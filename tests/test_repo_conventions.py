"""Behavioural contracts for cached repository conventions."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.modules.reviews.application.conventions import (
    ActiveConventionsPrompt,
    CachedConventions,
    ConventionsDraft,
    ConventionsFile,
    ConventionsRequest,
    GenerateRepoConventions,
    PolicyFilteredConventionsSource,
    RepositoryFile,
    RepositoryTreeInput,
    derive_languages,
)
from app.modules.reviews.application.conventions_prompt import (
    build_conventions_prompt,
    fit_conventions_request,
)
from app.modules.reviews.application.prompt_builder import ReviewRule
from tests.repo_conventions_fakes import AGENTS_SHA as AGENTS_SHA
from tests.repo_conventions_fakes import PROMPT_VERSION_ID as PROMPT_VERSION_ID
from tests.repo_conventions_fakes import REPOSITORY_ID as REPOSITORY_ID
from tests.repo_conventions_fakes import RUN_ID as RUN_ID
from tests.repo_conventions_fakes import SECOND_RUN_ID as SECOND_RUN_ID
from tests.repo_conventions_fakes import FakeModel as FakeModel
from tests.repo_conventions_fakes import FakeSource as FakeSource
from tests.repo_conventions_fakes import FakeStore as FakeStore
from tests.repo_conventions_fakes import FakeUnitOfWork as FakeUnitOfWork
from tests.repo_conventions_fakes import FakeUnitOfWorkFactory as FakeUnitOfWorkFactory
from tests.repo_conventions_fakes import draft as draft


def test_cache_hit_uses_exact_revision_key_without_a_model_call() -> None:
    cached = CachedConventions(
        repository_id=REPOSITORY_ID,
        agents_md_sha=AGENTS_SHA,
        prompt_version_id=PROMPT_VERSION_ID,
        key_patterns=("One.", "Two.", "Three."),
        recommendations=("One.", "Two.", "Three.", "Four.", "Five."),
        languages={"Python": 100},
    )
    source = FakeSource()
    model = FakeModel(draft())
    store = FakeStore(cached=cached)
    factory = FakeUnitOfWorkFactory(store)

    result = asyncio.run(
        GenerateRepoConventions(source, model, factory).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=("current/change.py",),
        )
    )

    assert result.cache_hit is True
    assert result.conventions == cached
    assert source.calls == ["agents"]
    assert model.calls == []
    assert store.saved == []
    assert store.requested_keys == [(REPOSITORY_ID, AGENTS_SHA, PROMPT_VERSION_ID)]
    assert store.traces == [
        (
            RUN_ID,
            (
                ConventionsFile(
                    path="current/change.py",
                    relevance="Changed in this pull request; apply cached repository conventions.",
                ),
            ),
        )
    ]
    assert [unit.commits for unit in factory.units] == [0, 1]


def test_active_conventions_v2_regenerates_cache_without_using_the_system_prompt_id() -> None:
    """A conventions prompt activation is part of the cache identity on its own."""
    system_prompt_id = UUID("00000000-0000-0000-0000-000000000599")
    conventions_v1 = ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1")
    conventions_v2 = ActiveConventionsPrompt(
        UUID("00000000-0000-0000-0000-000000000598"), "conventions v2"
    )
    source = FakeSource()
    model = FakeModel(draft())
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)
    generator = GenerateRepoConventions(source, model, factory)

    first = asyncio.run(
        generator.execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=conventions_v1,
            run_id=RUN_ID,
            changed_files=("app/main.py",),
        )
    )
    second = asyncio.run(
        generator.execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=conventions_v2,
            run_id=SECOND_RUN_ID,
            changed_files=("app/main.py",),
        )
    )

    assert system_prompt_id != conventions_v1.id
    assert first.cache_hit is False
    assert second.cache_hit is False
    assert [saved.prompt_version_id for saved in store.saved] == [
        conventions_v1.id,
        conventions_v2.id,
    ]
    assert store.requested_keys == [
        (REPOSITORY_ID, AGENTS_SHA, conventions_v1.id),
        (REPOSITORY_ID, AGENTS_SHA, conventions_v2.id),
    ]
    assert len(model.calls) == 2


def test_cache_miss_fetches_bounded_context_derives_languages_and_records_draft_files() -> None:
    source = FakeSource()
    model = FakeModel(draft())
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    result = asyncio.run(
        GenerateRepoConventions(source, model, factory).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=("app/main.py",),
        )
    )

    assert result.cache_hit is False
    assert result.conventions.languages == {"Python": 60, "TypeScript": 40}
    assert result.conventions.key_patterns == ("Pattern one.", "Pattern two.", "Pattern three.")
    assert source.calls == ["agents", "tree", "files:app/main.py,web/app.ts"]
    assert model.calls[0].languages == {"Python": 60, "TypeScript": 40}
    assert [file.path for file in store.traces[0][1]] == ["app/main.py"]
    assert len(store.saved) == 1
    assert [unit.commits for unit in factory.units] == [0, 1]


def test_cache_miss_passes_the_complete_versioned_conventions_request() -> None:
    source = FakeSource()
    model = FakeModel(
        {
            **draft(),
            "files": [
                {"path": "app/main.py", "relevance": "Application entrypoint."},
                {"path": "web/app.ts", "relevance": "Web application."},
            ],
        }
    )
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)
    prompt = ActiveConventionsPrompt(PROMPT_VERSION_ID, "stored conventions prompt")
    rules = (
        ReviewRule(
            name="Database boundary",
            include=("app/**/*.py",),
            exclude=("tests/**",),
            checks=("Use cases commit once.",),
        ),
    )

    asyncio.run(
        GenerateRepoConventions(source, model, factory).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=prompt,
            rules=rules,
            run_id=RUN_ID,
            changed_files=("app/main.py", "web/app.ts"),
        )
    )

    assert model.calls == [
        ConventionsRequest(
            system="stored conventions prompt",
            rules=rules,
            agents_md="Always use uv.",
            repo_tree=("app/main.py", "web/app.ts", "README.md"),
            repo_files=(
                RepositoryFile("app/main.py", 10, content="content for app/main.py"),
                RepositoryFile("web/app.ts", 10, content="content for web/app.ts"),
            ),
            languages={"Python": 60, "TypeScript": 40},
            changed_files=("app/main.py", "web/app.ts"),
        )
    ]


def test_conventions_request_limits_repository_files_to_ten() -> None:
    """The model never receives more than ten repository file payloads."""

    @dataclass
    class ManyFilesSource(FakeSource):
        async def fetch_tree(self, repository_id: UUID) -> RepositoryTreeInput:
            assert repository_id == REPOSITORY_ID
            self.calls.append("tree")
            return tuple(RepositoryFile(f"app/file-{index:02}.py", 10) for index in range(11))

    source = ManyFilesSource()
    model = FakeModel(
        {
            **draft(),
            "files": [{"path": "app/file-00.py", "relevance": "Application module."}],
        }
    )
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    asyncio.run(
        GenerateRepoConventions(source, model, factory).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=("app/file-00.py",),
        )
    )

    assert source.calls == [
        "agents",
        "tree",
        "files:app/file-00.py,app/file-01.py,app/file-02.py,app/file-03.py,app/file-04.py,"
        "app/file-05.py,app/file-06.py,app/file-07.py,app/file-08.py,app/file-09.py",
    ]
    assert [file.path for file in model.calls[0].repo_files] == [
        f"app/file-{index:02}.py" for index in range(10)
    ]
    assert (
        "[1 more repository file contexts omitted]" in build_conventions_prompt(model.calls[0]).user
    )


def test_conventions_request_limits_each_repository_file_to_three_hundred_lines() -> None:
    """The model receives only the first 300 lines of each fetched payload."""

    @dataclass
    class LongFileSource(FakeSource):
        async def fetch_files(
            self, repository_id: UUID, paths: tuple[str, ...]
        ) -> tuple[RepositoryFile, ...]:
            assert repository_id == REPOSITORY_ID
            self.calls.append(f"files:{','.join(paths)}")
            content = "".join(f"line {index}\n" for index in range(301))
            return (RepositoryFile("app/main.py", len(content), content=content),)

    source = LongFileSource()
    model = FakeModel(draft())
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    asyncio.run(
        GenerateRepoConventions(source, model, factory).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=("app/main.py",),
        )
    )

    content = model.calls[0].repo_files[0].content
    assert content is not None
    assert content.splitlines() == [f"line {index}" for index in range(300)]
    assert model.calls[0].repo_files[0].omitted_lines == 1
    assert '<line n="300">line 299</line>\n[1 more lines omitted]\n</file>' in (
        build_conventions_prompt(model.calls[0]).user
    )


def test_conventions_renderer_marks_all_known_omissions_and_escapes_content() -> None:
    request = ConventionsRequest(
        system="P",
        rules=(),
        agents_md=None,
        repo_tree=("a&b.py", "extra<.py"),
        repo_files=(RepositoryFile("a&b.py", 10, "x < y & z", omitted_lines=2),),
        languages={},
        changed_files=("a&b.py", *(f"f{index:03}.py" for index in range(100))),
        omitted_tree_paths=2,
    )

    user = build_conventions_prompt(request).user

    assert "<repo_tree>\na&amp;b.py\nextra&lt;.py\n[2 more paths omitted]\n</repo_tree>" in user
    assert (
        '<file path="a&amp;b.py">\n<line n="1">x &lt; y &amp; z</line>\n'
        "[2 more lines omitted]\n</file>"
    ) in user
    assert "[3 more repository file contexts omitted]" in user
    assert "f098.py\n[1 more changed paths omitted]\n</changed_files>" in user


def test_conventions_renderer_has_no_omission_marker_for_empty_or_complete_context() -> None:
    empty = ConventionsRequest("P", (), None, (), (), {}, ())
    complete = ConventionsRequest(
        "P",
        (),
        None,
        ("app/main.py",),
        (RepositoryFile("app/main.py", 1, "x"),),
        {},
        ("app/main.py",),
    )

    assert " more " not in build_conventions_prompt(empty).user
    assert " more " not in build_conventions_prompt(complete).user


def test_fitting_adds_prior_tree_omissions_to_the_exact_count() -> None:
    class CharCounter:
        def count(self, text: str) -> int:
            return len(text)

    request = ConventionsRequest("P", (), None, ("a.py", "b.py"), (), {}, (), 2)

    fitted = fit_conventions_request(request, max_prompt_tokens=0, counter=CharCounter())

    assert fitted.repo_tree == ()
    assert fitted.omitted_tree_paths == 4
    assert "[4 more paths omitted]" in build_conventions_prompt(fitted).user


def test_missing_selected_file_content_is_counted_as_omitted_context() -> None:
    @dataclass
    class MissingContentSource(FakeSource):
        async def fetch_files(
            self, repository_id: UUID, paths: tuple[str, ...]
        ) -> tuple[RepositoryFile, ...]:
            assert paths == ("app/main.py", "web/app.ts")
            return (RepositoryFile("app/main.py", 10, "content"),)

    model = FakeModel(draft())
    asyncio.run(
        GenerateRepoConventions(
            MissingContentSource(), model, FakeUnitOfWorkFactory(FakeStore())
        ).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=("app/main.py",),
        )
    )

    assert (
        "[2 more repository file contexts omitted]" in build_conventions_prompt(model.calls[0]).user
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"files": [], "key_patterns": ["a", "b"], "recommendations": ["a"] * 5},
        {**draft(), "unknown": True},
        {**draft(), "files": [{"path": "app/main.py", "relevance": "ok", "extra": True}]},
        {**draft(), "key_patterns": ["a" * 161, "Two.", "Three."]},
        {
            **draft(),
            "recommendations": [
                "Missing a provenance suffix.",
                "Recommendation two (from: standard/correctness)",
                "Recommendation three (from: standard/correctness)",
                "Recommendation four (from: standard/correctness)",
                "Recommendation five (from: standard/correctness)",
            ],
        },
    ],
)
def test_draft_rejects_malformed_model_output_before_save_or_trace(
    payload: dict[str, object],
) -> None:
    source = FakeSource()
    model = FakeModel(payload)
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    with pytest.raises(ValidationError):
        asyncio.run(
            GenerateRepoConventions(source, model, factory).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
                run_id=RUN_ID,
                changed_files=("app/main.py",),
            )
        )

    assert store.saved == []
    assert store.traces == []
    assert [unit.commits for unit in factory.units] == [0]


def test_draft_rejects_empty_files_for_a_changed_pull_request_before_save_or_trace() -> None:
    source = FakeSource()
    payload = draft()
    payload["files"] = []
    model = FakeModel(payload)
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    with pytest.raises(ValueError, match="at least one file"):
        asyncio.run(
            GenerateRepoConventions(source, model, factory).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
                run_id=RUN_ID,
                changed_files=("app/main.py",),
            )
        )

    assert store.saved == []
    assert store.traces == []
    assert [unit.commits for unit in factory.units] == [0]


def test_language_percentages_are_deterministic_and_ignore_unknown_extensions() -> None:
    languages = derive_languages(
        (
            RepositoryFile("ui/a.ts", 1),
            RepositoryFile("api/b.py", 1),
            RepositoryFile("README.md", 100),
            RepositoryFile("ui/c.tsx", 1),
        )
    )

    assert languages == {"Python": 34, "TSX": 33, "TypeScript": 33}


def test_draft_is_a_closed_strict_model() -> None:
    parsed = ConventionsDraft.model_validate(draft())

    assert parsed.files[0].path == "app/main.py"


def test_failed_atomic_cache_and_trace_write_never_commits() -> None:
    source = FakeSource()
    model = FakeModel(draft())
    factory = FakeUnitOfWorkFactory(FakeStore(fail_on_save=True))

    with pytest.raises(RuntimeError, match="trace write failed"):
        asyncio.run(
            GenerateRepoConventions(source, model, factory).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
                run_id=RUN_ID,
                changed_files=("app/main.py",),
            )
        )

    assert [unit.commits for unit in factory.units] == [0, 0]


def test_draft_rejects_files_from_another_pull_request_before_save_or_trace() -> None:
    source = FakeSource()
    model = FakeModel(draft())
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    with pytest.raises(ValueError, match="current pull request paths"):
        asyncio.run(
            GenerateRepoConventions(source, model, factory).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
                run_id=RUN_ID,
                changed_files=("other_pr.py",),
            )
        )

    assert store.saved == []
    assert store.traces == []


def test_cache_hit_records_the_current_pr_files_not_the_first_pr_draft() -> None:
    source = FakeSource()
    first_draft = draft()
    first_draft["files"] = [{"path": "first_pr.py", "relevance": "First pull request."}]
    model = FakeModel(first_draft)
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)
    generator = GenerateRepoConventions(source, model, factory)
    first_run = RUN_ID
    second_run = UUID("00000000-0000-0000-0000-000000000504")

    asyncio.run(
        generator.execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=first_run,
            changed_files=("first_pr.py",),
        )
    )
    second = asyncio.run(
        generator.execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=second_run,
            changed_files=("second_pr.py",),
        )
    )

    assert second.cache_hit is True
    assert [file.path for file in store.traces[0][1]] == ["first_pr.py"]
    assert [file.path for file in store.traces[1][1]] == ["second_pr.py"]
    assert store.traces[1][1][0].relevance == (
        "Changed in this pull request; apply cached repository conventions."
    )


def test_a_pull_request_over_the_traced_limit_keeps_every_path_in_the_trace() -> None:
    changed = tuple(f"src/module_{index:03}.py" for index in range(101))
    answer = dict(
        draft(),
        files=[{"path": path, "relevance": "changed module"} for path in changed[:100]],
    )
    model = FakeModel(answer)
    store = FakeStore()

    asyncio.run(
        GenerateRepoConventions(FakeSource(), model, FakeUnitOfWorkFactory(store)).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=changed,
        )
    )

    assert model.calls[0].traced_files == changed[:100]
    traced = store.traces[0][1]
    assert [file.path for file in traced] == list(changed)
    assert traced[-1].relevance.startswith("Changed in this pull request")


def test_cache_miss_shows_the_conventions_model_nothing_the_policy_withholds() -> None:
    source = FakeSource()
    model = FakeModel(draft())
    store = FakeStore()
    filtered = PolicyFilteredConventionsSource(source, lambda path: path.startswith("web/"))

    result = asyncio.run(
        GenerateRepoConventions(filtered, model, FakeUnitOfWorkFactory(store)).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=("app/main.py",),
            policy_key="1" * 64,
        )
    )

    # The actual conventions request: neither the name nor the content of web/app.ts.
    request = model.calls[0]
    assert request.repo_tree == ("app/main.py", "README.md")
    assert [file.path for file in request.repo_files] == ["app/main.py"]
    assert "web/app.ts" not in repr(request)
    # The ignored file is not even loaded.
    assert source.calls == ["agents", "tree", "files:app/main.py"]
    # Language shares are computed over what is left after the policy.
    assert request.languages == {"Python": 100}
    assert result.conventions.policy_key == "1" * 64
    assert store.requested_policy_keys == ["1" * 64]


def test_conventions_cached_under_another_ignore_policy_are_not_reused() -> None:
    cached = CachedConventions(
        repository_id=REPOSITORY_ID,
        agents_md_sha=AGENTS_SHA,
        prompt_version_id=PROMPT_VERSION_ID,
        key_patterns=("One.", "Two.", "Three."),
        recommendations=("One.", "Two.", "Three.", "Four.", "Five."),
        languages={"Python": 100},
        policy_key="1" * 64,
    )

    def generate(policy_key: str | None) -> tuple[bool, FakeModel]:
        model = FakeModel(draft())
        result = asyncio.run(
            GenerateRepoConventions(
                FakeSource(), model, FakeUnitOfWorkFactory(FakeStore(cached=cached))
            ).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
                run_id=RUN_ID,
                changed_files=("app/main.py",),
                policy_key=policy_key,
            )
        )
        return result.cache_hit, model

    assert generate("1" * 64)[0] is True
    changed_policy_hit, model = generate("2" * 64)
    assert changed_policy_hit is False
    assert len(model.calls) == 1
    assert generate(None)[0] is False


def test_filtered_source_drops_a_withheld_file_even_if_the_inner_source_returns_it() -> None:
    class Leaky(FakeSource):
        async def fetch_files(
            self, repository_id: UUID, paths: tuple[str, ...]
        ) -> tuple[RepositoryFile, ...]:
            return (
                RepositoryFile("app/main.py", 10, content="ok"),
                RepositoryFile("web/app.ts", 10, content="leak"),
            )

    filtered = PolicyFilteredConventionsSource(Leaky(), lambda path: path.startswith("web/"))

    files = asyncio.run(filtered.fetch_files(REPOSITORY_ID, ("app/main.py", "web/app.ts")))

    assert [file.path for file in files] == ["app/main.py"]


def test_conventions_provenance_guard_rejects_directory_traversal() -> None:
    from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode

    class TraversalSource(FakeSource):
        async def fetch_tree(self, repository_id: UUID) -> tuple[RepositoryFile, ...]:
            return (RepositoryFile("../secret.py", 50),)

        async def fetch_files(
            self, repository_id: UUID, paths: tuple[str, ...]
        ) -> tuple[RepositoryFile, ...]:
            return (RepositoryFile("../secret.py", 10, content="secret"),)

    model = FakeModel(draft())
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    with pytest.raises(PolicyError) as exc_info:
        asyncio.run(
            GenerateRepoConventions(TraversalSource(), model, factory).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
                run_id=RUN_ID,
                changed_files=("app/main.py",),
            )
        )
    assert exc_info.value.code == PolicyErrorCode.CONTEXT_VIOLATION
    assert "directory traversal" in exc_info.value.message
    # Pre-send guard stops call BEFORE model is invoked!
    assert len(model.calls) == 0


def test_conventions_provenance_guard_rejects_disallowed_file_in_tree_only() -> None:
    from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode

    class TreeDisallowedSource(FakeSource):
        async def fetch_tree(self, repository_id: UUID) -> tuple[RepositoryFile, ...]:
            return (
                RepositoryFile("app/main.py", 60),
                RepositoryFile("../secret.py", 50),
            )

        async def fetch_files(
            self, repository_id: UUID, paths: tuple[str, ...]
        ) -> tuple[RepositoryFile, ...]:
            return (RepositoryFile("app/main.py", 10, content="ok"),)

    model = FakeModel(draft())
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    with pytest.raises(PolicyError) as exc_info:
        asyncio.run(
            GenerateRepoConventions(TreeDisallowedSource(), model, factory).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
                run_id=RUN_ID,
                changed_files=("app/main.py",),
            )
        )
    assert exc_info.value.code == PolicyErrorCode.CONTEXT_VIOLATION
    assert len(model.calls) == 0
