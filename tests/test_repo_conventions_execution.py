"""Execution, normalization, budget, and cache-key tests for repository conventions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.modules.reviews.application.conventions import (
    ActiveConventionsPrompt,
    CachedConventions,
    ConventionsFile,
    ConventionsRequest,
    GeneratedConventions,
    GenerateRepoConventions,
    RepositoryFile,
    RepositorySnapshot,
    RepositoryTreeResult,
)
from app.modules.reviews.application.conventions_prompt import (
    build_conventions_prompt,
    fit_conventions_request,
)
from app.modules.reviews.application.policy_snapshot import PolicySnapshot
from app.modules.reviews.application.prompt_budget import EstimatedTokenCounter
from app.modules.reviews.application.prompt_builder import ReviewRule
from app.modules.reviews.infrastructure.llm.gateway import HeuristicTokenCounter
from tests.repo_conventions_fakes import (
    AGENTS_SHA,
    PROMPT_VERSION_ID,
    REPOSITORY_ID,
    RUN_ID,
    FakeModel,
    FakeSource,
    FakeStore,
    FakeUnitOfWorkFactory,
    draft,
)


def test_conventions_execution_with_passed_snapshot_and_agents_md() -> None:
    from dataclasses import replace

    from app.modules.reviews.application.llm import RunCallContext
    from app.modules.reviews.application.policy_snapshot import (
        CallManifest,
        ExecutionProfile,
        PolicySnapshot,
        PromptBindings,
    )
    from app.modules.reviews.infrastructure.llm.models import GatewayConventionsModel
    from tests.policy_snapshot_fakes import (
        make_policy_document_missing,
        make_policy_document_present,
    )

    agents_content = "Always use uv.\r\nSecond line.\r\n"

    class CrlfSource(FakeSource):
        async def fetch_agents_md(self, repository_id: UUID) -> RepositorySnapshot:
            assert repository_id == REPOSITORY_ID
            self.calls.append("agents")
            return RepositorySnapshot(content=agents_content, sha=AGENTS_SHA)

    snapshot = PolicySnapshot(
        schema_version=1,
        snapshot_id=uuid4(),
        run_id=RUN_ID,
        repository_id=REPOSITORY_ID,
        policy_base_sha="base_commit_sha_distinct_from_agents_blob",
        rules=make_policy_document_missing(".review/rules.md"),
        agents=make_policy_document_present("AGENTS.md", agents_content),
        ignore_patterns=(),
        ignore_digest="id_0",
        parser_profile="rules-markdown/v1",
        parser_version="4.0.0",
        matcher_version="review-ignore/v1",
        limits_version="policy-limits/v1",
        builtin_exclusions_version="builtin-exclusions/v1",
        priority_matcher_version="priority-matcher/v1",
        service_defaults_rule_version_id=uuid4(),
        defaults_checksum="282d61c2da897152046db742fbd9bfda061ba1c71ce32759d47e042c06b0ff52",
        prompt_bindings=PromptBindings("cs1", "cs2", "cs3"),
        execution_profile=ExecutionProfile.fast("m1", "m2"),
        policy_digest="digest_base",
    )

    model = FakeModel(draft())
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    result = asyncio.run(
        GenerateRepoConventions(CrlfSource(), model, factory).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=("app/main.py",),
            snapshot=snapshot,
        )
    )
    # R1 (#130): the snapshot's normalized AGENTS.md; the provider is not read again.
    assert result.agents_md == snapshot.agents.text
    assert len(model.calls) == 1
    assert model.calls[0].snapshot is snapshot

    # Verify GatewayConventionsModel builds manifest AFTER fit_conventions_request
    captured_manifests: list[CallManifest | None] = []

    class FakeGateway:
        def max_prompt_tokens(self, engine: object = None) -> int:
            return 300

        def call_timeout_s(self, engine: object = None) -> float:
            return 90.0

        def token_counter(self) -> HeuristicTokenCounter:
            return HeuristicTokenCounter(3.0)

        async def generate(self, task: object, run: object) -> object:
            captured_manifests.append(getattr(task, "base_manifest", None))

            class Resp:
                output = draft()

            return Resp()

    from app.modules.reviews.application.prompt_budget import token_counter_for
    from app.modules.reviews.infrastructure.llm.gateway import HeuristicTokenCounter

    conv_req = model.calls[0]
    large_tree = tuple(f"app/sub_{i}/file_{i}.py" for i in range(100))
    conv_req_large = replace(
        conv_req,
        repo_tree=large_tree,
    )
    run_ctx = RunCallContext(
        run_id=RUN_ID,
        workspace_id=uuid4(),
        attempt=1,
        engine="fast",
        deadline=datetime(2026, 10, 23, 18, 0, tzinfo=UTC),
    )
    gw_model = GatewayConventionsModel(FakeGateway(), run_ctx)  # type: ignore[arg-type]
    asyncio.run(gw_model.draft_conventions(request=conv_req_large))
    assert len(captured_manifests) == 1
    manifest = captured_manifests[0]
    assert manifest is not None
    counter = token_counter_for(snapshot.execution_profile.counter_version)
    fitted = fit_conventions_request(conv_req_large, max_prompt_tokens=300, counter=counter)
    assert len(fitted.repo_tree) < len(large_tree)
    tree_blocks = [b for b in manifest.blocks if b.block_id.startswith("tree-")]
    assert len(tree_blocks) == len(fitted.repo_tree)
    assert len(tree_blocks) < len(large_tree)


def test_conventions_execution_with_bom_and_lone_cr_in_agents_md() -> None:
    from app.modules.reviews.application.policy_documents import normalize_document
    from app.modules.reviews.application.policy_snapshot import (
        ExecutionProfile,
        PolicySnapshot,
        PromptBindings,
    )
    from tests.policy_snapshot_fakes import (
        make_policy_document_missing,
        make_policy_document_present,
    )

    raw_agents_bytes = b"\xef\xbb\xbfAlways use uv.\rLone CR line.\r\nCRLF line.\n"
    normalized_agents = normalize_document("AGENTS.md", raw_agents_bytes, blob_oid="blob_oid_123")

    class RawAgentsSource(FakeSource):
        async def fetch_agents_md(self, repository_id: UUID) -> RepositorySnapshot:
            # Source returns string containing BOM and lone CR
            content = raw_agents_bytes.decode("utf-8")
            return RepositorySnapshot(content=content, sha=AGENTS_SHA)

    snapshot = PolicySnapshot(
        schema_version=1,
        snapshot_id=uuid4(),
        run_id=RUN_ID,
        repository_id=REPOSITORY_ID,
        policy_base_sha="base_commit_sha",
        rules=make_policy_document_missing(".review/rules.md"),
        agents=make_policy_document_present("AGENTS.md", normalized_agents.text or ""),
        ignore_patterns=(),
        ignore_digest="id_0",
        parser_profile="rules-markdown/v1",
        parser_version="4.0.0",
        matcher_version="review-ignore/v1",
        limits_version="policy-limits/v1",
        builtin_exclusions_version="builtin-exclusions/v1",
        priority_matcher_version="priority-matcher/v1",
        service_defaults_rule_version_id=uuid4(),
        defaults_checksum="282d61c2da897152046db742fbd9bfda061ba1c71ce32759d47e042c06b0ff52",
        prompt_bindings=PromptBindings("cs1", "cs2", "cs3"),
        execution_profile=ExecutionProfile.fast("m1", "m2"),
        policy_digest="digest_base",
    )

    model = FakeModel(draft())
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    _ = asyncio.run(
        GenerateRepoConventions(RawAgentsSource(), model, factory).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=("app/main.py",),
            snapshot=snapshot,
        )
    )
    assert len(model.calls) == 1
    req = model.calls[0]
    assert req.snapshot is snapshot


@pytest.mark.parametrize(
    ("raw_agents_md", "expected_agents_md"),
    [
        ("\ufeffAlways use uv.\nKeep diffs small.\n", "Always use uv.\nKeep diffs small.\n"),
        ("Always use uv.\rKeep diffs small.\n", "Always use uv.\nKeep diffs small.\n"),
        (
            "\ufeffAlways use uv.\r\nKeep diffs small.\rDone.\n",
            "Always use uv.\nKeep diffs small.\nDone.\n",
        ),
    ],
)
def test_conventions_without_snapshot_normalizes_bom_and_line_endings(
    raw_agents_md: str, expected_agents_md: str
) -> None:
    from hashlib import sha256

    from app.modules.reviews.application.llm import RunCallContext
    from app.modules.reviews.application.prompt_builder import xml_container, xml_text
    from app.modules.reviews.infrastructure.llm.gateway import (
        HeuristicTokenCounter,
        StructuredTask,
    )
    from app.modules.reviews.infrastructure.llm.models import GatewayConventionsModel

    class RawAgentsSource(FakeSource):
        async def fetch_agents_md(self, repository_id: UUID) -> RepositorySnapshot:
            return RepositorySnapshot(content=raw_agents_md, sha=AGENTS_SHA)

    captured_tasks: list[StructuredTask] = []

    class FakeGateway:
        def max_prompt_tokens(self, engine: object = None) -> int:
            return 4_000

        def call_timeout_s(self, engine: object = None) -> float:
            return 90.0

        def token_counter(self) -> HeuristicTokenCounter:
            return HeuristicTokenCounter(4.0)

        async def generate(self, task: StructuredTask, run: object) -> object:
            captured_tasks.append(task)

            class Resp:
                output = draft()

            return Resp()

    run_ctx = RunCallContext(
        run_id=RUN_ID,
        workspace_id=uuid4(),
        attempt=1,
        engine="fast",
        deadline=datetime(2026, 10, 23, 18, 0, tzinfo=UTC),
    )
    store = FakeStore()
    factory = FakeUnitOfWorkFactory(store)

    _ = asyncio.run(
        GenerateRepoConventions(
            RawAgentsSource(),
            GatewayConventionsModel(FakeGateway(), run_ctx),  # type: ignore[arg-type]
            factory,
        ).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v1"),
            run_id=RUN_ID,
            changed_files=("app/main.py",),
            snapshot=None,
        )
    )
    assert len(captured_tasks) == 1
    task = captured_tasks[0]
    user_prompt = task.messages[1].content
    assert "\ufeff" not in user_prompt
    assert "\r" not in user_prompt
    assert xml_container("agents_md", xml_text(expected_agents_md)) in user_prompt

    assert task.base_manifest is not None
    agents_block = next(b for b in task.base_manifest.blocks if b.block_id == "agents-md")
    assert agents_block.content_sha256 == sha256(expected_agents_md.encode("utf-8")).hexdigest()
    assert agents_block.shown_line_count == len(expected_agents_md.splitlines())


def test_draft_conventions_counter_v1_matches_transport() -> None:
    import json
    from dataclasses import replace

    import httpx

    from app.modules.reviews.application.policy_snapshot import (
        ExecutionProfile,
        PolicySnapshot,
        PromptBindings,
    )
    from app.modules.reviews.infrastructure.llm.models import GatewayConventionsModel
    from tests.llm_gateway_fakes import completion
    from tests.policy_snapshot_fakes import (
        make_policy_document_missing,
    )
    from tests.test_llm_gateway import Harness

    snapshot = PolicySnapshot(
        schema_version=1,
        snapshot_id=uuid4(),
        run_id=RUN_ID,
        repository_id=REPOSITORY_ID,
        policy_base_sha="base_commit_sha",
        rules=make_policy_document_missing(".review/rules.md"),
        agents=make_policy_document_missing("AGENTS.md"),
        ignore_patterns=(),
        ignore_digest="id_0",
        parser_profile="rules-markdown/v1",
        parser_version="4.0.0",
        matcher_version="review-ignore/v1",
        limits_version="policy-limits/v1",
        builtin_exclusions_version="builtin-exclusions/v1",
        priority_matcher_version="priority-matcher/v1",
        service_defaults_rule_version_id=uuid4(),
        defaults_checksum="282d61c2da897152046db742fbd9bfda061ba1c71ce32759d47e042c06b0ff52",
        prompt_bindings=PromptBindings("cs1", "cs2", "cs3"),
        execution_profile=replace(ExecutionProfile.fast("m1", "m2"), counter_version="counter/v1"),
        policy_digest="digest_base",
    )

    tree = tuple(f"app/path_{i:04d}/module_{i:04d}.py" for i in range(1, 10000))
    req_v1 = ConventionsRequest(
        system="SYS",
        rules=(),
        agents_md=None,
        repo_tree=tree,
        repo_files=(),
        languages={},
        changed_files=("app/main.py",),
        snapshot=snapshot,
    )

    harness = Harness([completion(json.dumps(draft()))])

    async def exercise() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(harness._handle)) as client:
            gw = harness.gateway(client)
            model = GatewayConventionsModel(gw, harness.run)
            await model.draft_conventions(request=req_v1)

    asyncio.run(exercise())
    body = json.loads(harness.requests[0].content)
    text = body["messages"][1]["content"]
    tree_count = text.count("module_")
    # 7164 paths fitted under counter/v1 (vs 5370 under counter/v2) in the profile's 52k send
    # budget (60k input minus 8k output): the snapshot path fits on send_budget_for (#130).
    assert tree_count == 7164
    assert tree_count > 5370


def test_legacy_conventions_fit_on_the_gateway_prompt_budget() -> None:
    # The legacy branch fits on the gateway's own budget (59k here) with its own counter; the
    # snapshot path's send budget and pinned counter never apply to it.
    import json

    import httpx

    from app.modules.reviews.infrastructure.llm.models import GatewayConventionsModel
    from tests.llm_gateway_fakes import completion
    from tests.test_llm_gateway import Harness

    request = ConventionsRequest(
        system="SYS",
        rules=(),
        agents_md=None,
        repo_tree=tuple(f"app/path_{i:04d}/module_{i:04d}.py" for i in range(8000)),
        repo_files=(),
        languages={},
        changed_files=("app/main.py",),
    )
    harness = Harness([completion(json.dumps(draft()))])

    async def exercise() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(harness._handle)) as client:
            model = GatewayConventionsModel(harness.gateway(client), harness.run)
            await model.draft_conventions(request=request)

    asyncio.run(exercise())
    text = json.loads(harness.requests[0].content)["messages"][1]["content"]
    assert text.count("module_") == 6095
    assert "[1905 more paths omitted]" in text


# ---------- #130 F1-10: snapshot-path conventions (R1, R18) ----------


def _conventions_snapshot(agents: str | None, *, max_input_tokens: int = 60_000) -> PolicySnapshot:
    from app.modules.reviews.application.policy_snapshot import ExecutionProfile, PromptBindings
    from tests.policy_snapshot_fakes import (
        make_policy_document_missing,
        make_policy_document_present,
    )

    return PolicySnapshot(
        schema_version=1,
        snapshot_id=uuid4(),
        run_id=RUN_ID,
        repository_id=REPOSITORY_ID,
        policy_base_sha="c" * 40,
        rules=make_policy_document_missing(".review/rules.md"),
        agents=(
            make_policy_document_missing("AGENTS.md")
            if agents is None
            else make_policy_document_present("AGENTS.md", agents, blob_oid="b" * 40)
        ),
        ignore_patterns=(),
        ignore_digest="id_0",
        parser_profile="rules-markdown/v1",
        parser_version="4.0.0",
        matcher_version="review-ignore/v1",
        limits_version="policy-limits/v1",
        builtin_exclusions_version="builtin-exclusions/v1",
        priority_matcher_version="priority-matcher/v1",
        service_defaults_rule_version_id=uuid4(),
        defaults_checksum="282d61c2da897152046db742fbd9bfda061ba1c71ce32759d47e042c06b0ff52",
        prompt_bindings=PromptBindings("cs1", "cs2", "cs3"),
        execution_profile=replace(
            ExecutionProfile.fast("m1", "m2"), max_input_tokens=max_input_tokens
        ),
        policy_digest="digest_base",
    )


@pytest.mark.parametrize(
    ("agents", "text", "sha"),
    [
        ("Snapshot rules.\r\nSecond line.\r\n", "Snapshot rules.\nSecond line.\n", "b" * 40),
        (None, None, None),
    ],
    ids=["present", "missing"],
)
def test_snapshot_path_conventions_take_agents_md_from_the_snapshot_without_a_fetch(
    agents: str | None, text: str | None, sha: str | None
) -> None:
    # R1: fetch_agents_md is the unchecked second read; the snapshot's document replaces it,
    # in the model input, the cache key and the result.
    source = FakeSource()
    store = FakeStore()
    model = FakeModel(draft())

    result = asyncio.run(
        GenerateRepoConventions(source, model, FakeUnitOfWorkFactory(store)).execute(
            repository_id=REPOSITORY_ID,
            conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v2"),
            run_id=RUN_ID,
            changed_files=("app/main.py",),
            snapshot=_conventions_snapshot(agents),
        )
    )

    assert "agents" not in source.calls
    assert model.calls[0].agents_md == text
    assert model.calls[0].agents_md_sha == sha
    assert store.requested_keys == [(REPOSITORY_ID, sha, PROMPT_VERSION_ID)]
    assert store.saved[0].agents_md_sha == sha
    assert result.agents_md == text


def test_snapshot_path_conventions_build_no_manifest_and_guard_before_the_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # R18: the model fits, then builds the one manifest and guards it; a legacy run keeps
    # the use case's pre-fit manifest and guard.
    import app.modules.reviews.application.conventions as conventions_module
    from app.modules.reviews.application.prompt_budget import (
        verify_provenance_pre_send_guard as guard,
    )

    built: list[str] = []
    guarded: list[str] = []
    build = conventions_module.build_conventions_manifest

    def spy_build(*args: Any, **kwargs: Any) -> object:
        built.append("manifest")
        return build(*args, **kwargs)

    def spy_guard(*args: Any, **kwargs: Any) -> None:
        guarded.append("guard")
        guard(*args, **kwargs)

    monkeypatch.setattr(conventions_module, "build_conventions_manifest", spy_build)
    monkeypatch.setattr(conventions_module, "verify_provenance_pre_send_guard", spy_guard)

    def run(snapshot: PolicySnapshot | None) -> None:
        asyncio.run(
            GenerateRepoConventions(
                FakeSource(), FakeModel(draft()), FakeUnitOfWorkFactory(FakeStore())
            ).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v2"),
                run_id=RUN_ID,
                changed_files=("app/main.py",),
                snapshot=snapshot,
            )
        )

    run(_conventions_snapshot("Use uv.\n"))
    assert (built, guarded) == ([], [])
    run(None)
    assert (built, guarded) == (["manifest"], ["guard"])


class _BudgetGateway:
    """The gateway's prompt window is wide: only the snapshot profile can narrow it."""

    def __init__(self) -> None:
        self.tasks: list[object] = []

    def max_prompt_tokens(self, engine: object = None) -> int:
        return 100_000

    def call_timeout_s(self, engine: object = None) -> float:
        return 90.0

    def token_counter(self) -> HeuristicTokenCounter:
        return HeuristicTokenCounter(3.0)

    async def generate(self, task: object, run: object) -> object:
        self.tasks.append(task)
        return SimpleNamespace(output=draft())


def _gateway_manifest(snapshot: PolicySnapshot | None, request: ConventionsRequest) -> Any:
    from app.modules.reviews.application.llm import RunCallContext
    from app.modules.reviews.application.policy_snapshot import CallManifest
    from app.modules.reviews.infrastructure.llm.models import GatewayConventionsModel

    gateway = _BudgetGateway()
    run = RunCallContext(
        run_id=RUN_ID,
        workspace_id=uuid4(),
        attempt=1,
        engine="fast",
        deadline=datetime(2026, 10, 25, 18, 0, tzinfo=UTC),
    )
    model = GatewayConventionsModel(gateway, run)  # type: ignore[arg-type]
    asyncio.run(model.draft_conventions(request=replace(request, snapshot=snapshot)))
    (task,) = gateway.tasks
    manifest = task.base_manifest  # type: ignore[attr-defined]
    assert isinstance(manifest, CallManifest)
    return manifest


def test_snapshot_conventions_fit_on_the_profile_send_budget_and_count_every_block() -> None:
    # Plan "Conventions (R18)": the snapshot path fits on send_budget_for (the conventions call
    # takes the review route), then builds the manifest with the pinned counter.
    request = ConventionsRequest(
        system="SYS",
        rules=(),
        agents_md=None,
        repo_tree=tuple(f"app/sub_{index:03d}/module.py" for index in range(100)),
        repo_files=(),
        languages={},
        changed_files=("app/main.py",),
    )
    # 8_300 input tokens minus the default 8_000 output tokens: a 300-token send budget.
    snapshot = _conventions_snapshot(None, max_input_tokens=8_300)

    snapshot_manifest = _gateway_manifest(snapshot, request)
    legacy_manifest = _gateway_manifest(None, request)

    def tree(manifest: Any) -> int:
        return sum(block.block_id.startswith("tree-") for block in manifest.blocks)

    fitted = fit_conventions_request(
        replace(request, snapshot=snapshot), max_prompt_tokens=300, counter=EstimatedTokenCounter()
    )
    assert tree(snapshot_manifest) == len(fitted.repo_tree) == 30
    assert tree(legacy_manifest) == 100
    assert all(block.tokens is not None for block in snapshot_manifest.blocks)
    assert all(block.tokens is None for block in legacy_manifest.blocks)


def test_snapshot_conventions_manifest_counts_each_block_as_rendered() -> None:
    from app.modules.reviews.application.conventions import build_conventions_manifest

    request = ConventionsRequest(
        system="SYS",
        rules=(ReviewRule(name="Uv", include=(), exclude=(), checks=("Use uv.",)),),
        agents_md="Snapshot rules.\n",
        repo_tree=("app/main.py",),
        repo_files=(RepositoryFile("app/main.py", 6, "x = 1\n"),),
        languages={},
        changed_files=("app/main.py",),
    )
    snapshot = _conventions_snapshot("Snapshot rules.\n")

    manifest = build_conventions_manifest(
        request, snapshot=snapshot, counter=EstimatedTokenCounter()
    )

    assert [(block.block_id, block.tokens) for block in manifest.blocks] == [
        ("agents-md", 14),
        ("service-defaults", 34),
        ("file-0", 20),
        ("tree-0", 4),
        ("changed-0", 4),
    ]


def test_conventions_manifest_lists_only_what_the_prompt_shows() -> None:
    # CVS §5.1: one block per rendered item. The prompt shows the first 100 changed paths with
    # a count for the rest, and no file without content; neither omission becomes a block.
    from app.modules.reviews.application.conventions import build_conventions_manifest

    changed = tuple(f"app/changed_{index:03d}.py" for index in range(150))
    request = ConventionsRequest(
        system="SYS",
        rules=(),
        agents_md=None,
        repo_tree=("app/a.py", "app/b.py"),
        repo_files=(
            RepositoryFile("app/a.py", 6, None),
            RepositoryFile("app/b.py", 6, "x = 1\n"),
        ),
        languages={},
        changed_files=changed,
    )

    manifest = build_conventions_manifest(request)
    user = build_conventions_prompt(request).user

    blocks = [(block.block_id, block.path) for block in manifest.blocks]
    assert blocks == [
        ("file-0", "app/b.py"),
        ("tree-0", "app/a.py"),
        ("tree-1", "app/b.py"),
        *((f"changed-{index}", changed[index]) for index in range(100)),
    ]
    assert '<file path="app/a.py">' not in user
    assert "[50 more changed paths omitted]" in user
    assert "app/changed_100.py" not in user


# ---------- #130 F1-11: snapshot-path conventions keyed by repo-conventions-v2 (R5) ----------


def test_conventions_cache_key_is_the_v2_digest_of_the_pinned_identities() -> None:
    from app.modules.reviews.application.conventions import conventions_cache_key

    snapshot = _conventions_snapshot("Use uv.\n")

    assert conventions_cache_key(snapshot, "1" * 64) == (
        "87a6fa0474211d71d3e55f3746007cb3e8a7b2b546add2569aaa7d84aad48f2a"
    )


def _profile_change(**changes: Any) -> Callable[[PolicySnapshot], PolicySnapshot]:
    return lambda snapshot: replace(
        snapshot, execution_profile=replace(snapshot.execution_profile, **changes)
    )


def _bindings_change(**changes: Any) -> Callable[[PolicySnapshot], PolicySnapshot]:
    return lambda snapshot: replace(
        snapshot, prompt_bindings=replace(snapshot.prompt_bindings, **changes)
    )


def _document_change(path: str, text: str) -> Callable[[PolicySnapshot], PolicySnapshot]:
    from tests.policy_snapshot_fakes import make_policy_document_present

    document = make_policy_document_present(path, text, blob_oid="d" * 40)
    if path == ".review/rules.md":
        return lambda snapshot: replace(snapshot, rules=document)
    return lambda snapshot: replace(snapshot, agents=document)


@pytest.mark.parametrize(
    "change",
    [
        _document_change(".review/rules.md", "## Ignore\n- docs/**\n"),
        _document_change("AGENTS.md", "Use poetry.\n"),
        _bindings_change(conventions_id=UUID(int=7)),
        _bindings_change(conventions_checksum="x"),
        _profile_change(counter_version="counter/v1"),
        # The service defaults are rendered into the prompt (its service-defaults block).
        lambda snapshot: replace(snapshot, defaults_checksum="0" * 64),
    ],
    ids=[
        "rules-md",
        "agents-md",
        "conventions-prompt-id",
        "conventions-prompt-checksum",
        "counter",
        "defaults",
    ],
)
def test_conventions_cache_key_changes_with_the_policy_agents_md_prompt_and_counter(
    change: Callable[[PolicySnapshot], PolicySnapshot],
) -> None:
    from app.modules.reviews.application.conventions import conventions_cache_key

    snapshot = _conventions_snapshot("Use uv.\n")

    assert conventions_cache_key(change(snapshot), "1" * 64) != conventions_cache_key(
        snapshot, "1" * 64
    )


@pytest.mark.parametrize(
    "change",
    [
        # Another PR base with the same policy: the base and the digest that covers it.
        lambda snapshot: replace(snapshot, policy_base_sha="e" * 40, policy_digest="digest_other"),
        _bindings_change(review_system_checksum="y", review_system_id=UUID(int=8)),
        _bindings_change(verifier_checksum="z", verifier_id=UUID(int=9)),
        _profile_change(tokenizer_version="tokenizer/v9"),
        _profile_change(response_schema_version="schema/v9"),
        _profile_change(recovery_profile_version="recovery/v9"),
        _profile_change(budget_profile_version="budget/v9"),
    ],
    ids=[
        "pr-base",
        "review-prompt",
        "verifier-prompt",
        "tokenizer",
        "response-schema",
        "recovery",
        "budget",
    ],
)
def test_conventions_cache_key_ignores_the_pr_base_and_the_other_pins(
    change: Callable[[PolicySnapshot], PolicySnapshot],
) -> None:
    # Tech lead, 2026-10-25 (TL-7): a miss only when the policy, AGENTS.md or the conventions
    # prompt changes, so a repository's next pull request reuses the entry.
    from app.modules.reviews.application.conventions import conventions_cache_key

    snapshot = _conventions_snapshot("Use uv.\n")

    assert conventions_cache_key(change(snapshot), "1" * 64) == conventions_cache_key(
        snapshot, "1" * 64
    )


@pytest.mark.parametrize(
    "version", ["matcher_version", "builtin_exclusions_version", "limits_version"]
)
def test_conventions_cache_key_covers_the_ignore_versions_through_the_ignore_digest(
    version: str,
) -> None:
    # The stage's ignore key starts from ignore_digest, which hashes the matcher, built-in
    # exclusion and limits versions; the integrity check refuses a snapshot whose stored
    # digest does not re-hash from them, so they need no field of their own in the key.
    from app.modules.reviews.application.conventions import conventions_cache_key
    from app.modules.reviews.application.review_ignore import ignore_digest

    snapshot = _conventions_snapshot("Use uv.\n")
    versions = {
        "matcher_version": snapshot.matcher_version,
        "builtin_exclusions_version": snapshot.builtin_exclusions_version,
        "limits_version": snapshot.limits_version,
    }
    current = ignore_digest(snapshot.ignore_patterns, **versions)
    changed = ignore_digest(snapshot.ignore_patterns, **{**versions, version: "other/v9"})
    changes: dict[str, Any] = {version: "other/v9", "ignore_digest": changed}

    assert conventions_cache_key(replace(snapshot, **changes), changed) != conventions_cache_key(
        snapshot, current
    )


def test_conventions_cache_key_keeps_the_rename_and_copy_taint_of_the_policy_key() -> None:
    # The stage's policy key folds a newly tainted rename or copy path into the ignore digest;
    # the v2 key is built over that value, so such an entry is not reused.
    from app.modules.reviews.application.conventions import conventions_cache_key

    snapshot = _conventions_snapshot("Use uv.\n")

    assert conventions_cache_key(snapshot, "1" * 64) != conventions_cache_key(snapshot, "2" * 64)
    assert conventions_cache_key(snapshot, None) != conventions_cache_key(snapshot, "1" * 64)


@dataclass
class KeyedStore(FakeStore):
    """A cache that keeps one entry per full key, like the unique key of repo_conventions."""

    entries: dict[tuple[UUID, str | None, UUID, str | None], CachedConventions] = field(
        default_factory=dict
    )

    async def get(
        self,
        repository_id: UUID,
        agents_md_sha: str | None,
        prompt_version_id: UUID,
        policy_key: str | None = None,
    ) -> CachedConventions | None:
        self.requested_policy_keys.append(policy_key)
        return self.entries.get((repository_id, agents_md_sha, prompt_version_id, policy_key))

    async def save_and_record_trace(
        self,
        run_id: UUID,
        conventions: CachedConventions,
        trace_files: tuple[ConventionsFile, ...],
    ) -> CachedConventions:
        key = (
            conventions.repository_id,
            conventions.agents_md_sha,
            conventions.prompt_version_id,
            conventions.policy_key,
        )
        return self.entries.setdefault(key, conventions)


def test_a_v2_key_misses_an_entry_under_the_legacy_key_and_hits_on_a_repeat() -> None:
    from app.modules.reviews.application.conventions import conventions_cache_key

    snapshot = _conventions_snapshot("Use uv.\n")
    # The entry a v3 run left for the same repository, AGENTS.md revision and prompt row.
    legacy = CachedConventions(
        REPOSITORY_ID, "b" * 40, PROMPT_VERSION_ID, ("old",), ("old",), {}, policy_key="1" * 64
    )
    store = KeyedStore()
    store.entries[(REPOSITORY_ID, "b" * 40, PROMPT_VERSION_ID, "1" * 64)] = legacy
    model = FakeModel(draft())
    v2 = conventions_cache_key(snapshot, "1" * 64)

    def run() -> GeneratedConventions:
        return asyncio.run(
            GenerateRepoConventions(FakeSource(), model, FakeUnitOfWorkFactory(store)).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "conventions v2"),
                run_id=RUN_ID,
                changed_files=("app/main.py",),
                policy_key=v2,
                snapshot=snapshot,
            )
        )

    first, second = run(), run()

    assert (first.cache_hit, second.cache_hit) == (False, True)
    assert len(model.calls) == 1
    assert store.requested_policy_keys == [v2, v2]
    assert second.conventions.key_patterns != legacy.key_patterns


@pytest.mark.parametrize(("listing", "sizes"), [(False, True), (True, False)])
def test_incomplete_discovery_stops_before_model_or_new_cache_save(
    listing: bool, sizes: bool
) -> None:
    from app.modules.reviews.application.run_failures import RequiredSourceUnavailable

    class IncompleteSource(FakeSource):
        async def fetch_tree(self, repository_id: UUID) -> RepositoryTreeResult:
            self.calls.append("tree")
            return RepositoryTreeResult(
                (RepositoryFile("app/main.py", 60),), listing, sizes, ("sizes_incomplete",)
            )

    source = IncompleteSource()
    store = FakeStore()
    model = FakeModel(draft())
    with pytest.raises(RequiredSourceUnavailable) as error:
        asyncio.run(
            GenerateRepoConventions(source, model, FakeUnitOfWorkFactory(store)).execute(
                repository_id=REPOSITORY_ID,
                conventions_prompt=ActiveConventionsPrompt(PROMPT_VERSION_ID, "system"),
                run_id=RUN_ID,
                changed_files=("app/main.py",),
            )
        )
    assert error.value.error_code == "diff_fetch_failed"
    assert model.calls == [] and store.saved == [] and source.calls == ["agents", "tree"]


def test_gateway_conventions_snapshot_path_blocks_unsafe_path_before_gateway() -> None:
    from app.modules.reviews.application.llm import RunCallContext
    from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode
    from app.modules.reviews.infrastructure.llm.models import GatewayConventionsModel

    snapshot = _conventions_snapshot("Use uv.\n")

    class RecordingGateway:
        def __init__(self) -> None:
            self.tasks: list[object] = []

        def max_prompt_tokens(self, engine: object = None) -> int:
            return 4000

        def call_timeout_s(self, engine: object = None) -> float:
            return 90.0

        def token_counter(self) -> HeuristicTokenCounter:
            return HeuristicTokenCounter(3.0)

        async def generate(self, task: object, run: object) -> object:
            self.tasks.append(task)
            return object()

    gateway = RecordingGateway()
    run_ctx = RunCallContext(
        run_id=RUN_ID,
        workspace_id=uuid4(),
        attempt=1,
        engine="fast",
        deadline=datetime(2026, 10, 23, 18, 0, tzinfo=UTC),
    )
    model = GatewayConventionsModel(gateway, run_ctx)  # type: ignore[arg-type]
    req = ConventionsRequest(
        system="conventions",
        rules=(),
        agents_md=None,
        repo_tree=("../secret.py",),
        repo_files=(),
        languages={},
        changed_files=("app/main.py",),
        snapshot=snapshot,
    )
    with pytest.raises(PolicyError) as exc_info:
        asyncio.run(model.draft_conventions(request=req))
    assert exc_info.value.code is PolicyErrorCode.CONTEXT_VIOLATION
    assert gateway.tasks == []
