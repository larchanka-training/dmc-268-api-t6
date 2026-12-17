"""Unit tests for Repository.skipTitleKeywords validation and normalization (#447 Part 1)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.common.application.title_keywords import (
    TITLE_KEYWORD_MAX_ITEMS,
    TITLE_KEYWORD_MAX_LENGTH,
    match_title_keyword,
    normalize_title_keywords,
)
from app.modules.repositories.api.dtos import RepositoryUpdateDto


def test_normalize_trims_edges_preserves_internal_spaces_and_accepts_20_items_of_100_chars() -> (
    None
):
    assert normalize_title_keywords([]) == []
    assert normalize_title_keywords(["  [skip review]  ", " WIP: ", "draft"]) == [
        "[skip review]",
        "WIP:",
        "draft",
    ]
    exact_20 = [f"k{i:02d}" + ("x" * (TITLE_KEYWORD_MAX_LENGTH - 3)) for i in range(20)]
    assert len(exact_20) == TITLE_KEYWORD_MAX_ITEMS
    assert all(len(item) == TITLE_KEYWORD_MAX_LENGTH for item in exact_20)
    assert normalize_title_keywords(exact_20) == exact_20


@pytest.mark.parametrize(
    "keywords",
    [
        pytest.param([f"k{i}" for i in range(21)], id="more-than-20"),
        pytest.param([""], id="empty"),
        pytest.param(["   "], id="spaces-only"),
        pytest.param(["a" * 101], id="over-100-chars"),
        pytest.param(["WIP\x00"], id="nul-control-char"),
        pytest.param(["WIP\n"], id="newline-control-char"),
        pytest.param(["\tWIP"], id="tab-control-char"),
        pytest.param(["WIP\x1f"], id="unit-separator-control-char"),
        pytest.param(["WIP\x7f"], id="del-control-char"),
        pytest.param(["WIP\u200b"], id="zero-width-space-format-char"),
        pytest.param(["WIP\u202e"], id="bidi-rlo-format-char"),
        pytest.param(["WIP\u2028"], id="line-separator-char"),
        pytest.param(["WIP\u2029"], id="paragraph-separator-char"),
        pytest.param(["WIP\ud800"], id="lone-surrogate"),
        pytest.param(["WIP`foo"], id="backtick"),
        pytest.param(["WIP", "wip"], id="ascii-casefold-duplicate"),
        pytest.param(["  WIP  ", "wip"], id="trimmed-casefold-duplicate"),
        pytest.param(["Straße", "STRASSE"], id="unicode-casefold-duplicate"),
    ],
)
def test_normalize_rejects_invalid_title_keywords(keywords: list[str]) -> None:
    with pytest.raises(ValueError):
        normalize_title_keywords(keywords)


def test_repository_update_dto_validates_and_trims_skip_title_keywords() -> None:
    dto = RepositoryUpdateDto.model_validate({"skipTitleKeywords": ["  [skip review]  ", "WIP:"]})
    assert dto.skip_title_keywords == ["[skip review]", "WIP:"]

    cleared = RepositoryUpdateDto.model_validate({"skipTitleKeywords": []})
    assert cleared.skip_title_keywords == []

    with pytest.raises(ValidationError):
        RepositoryUpdateDto.model_validate({"skipTitleKeywords": None})
    with pytest.raises(ValidationError):
        RepositoryUpdateDto.model_validate({"skipTitleKeywords": ["WIP", "wip"]})


@pytest.mark.parametrize(
    ("title", "keywords", "expected"),
    [
        ("[WIP] Fix login flow", ["wip"], "wip"),
        ("Fix swipe navigation", ["WIP"], "WIP"),
        ("Big Straße refactor", ["STRASSE"], "STRASSE"),
        ("Draft feature: wait for review", ["[skip]", "Draft"], "Draft"),
        ("[WIP] Clean architecture", [], None),
        ("", ["wip"], None),
        ("Clean architecture", ["wip", "draft"], None),
    ],
)
def test_match_title_keyword_uses_casefold_and_returns_configured_keyword(
    title: str, keywords: list[str], expected: str | None
) -> None:
    assert match_title_keyword(title, keywords) == expected
