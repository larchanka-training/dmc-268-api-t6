"""Validation and normalization for ``Repository.skipTitleKeywords`` (SD §6.1, #447)."""

from __future__ import annotations

import unicodedata
from collections.abc import Sequence

TITLE_KEYWORD_MAX_ITEMS = 20
TITLE_KEYWORD_MAX_LENGTH = 100


_FORBIDDEN_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def _validate_characters(raw: str) -> None:
    """Reject control/format/separator chars, lone surrogates, and backticks before trimming."""
    for char in raw:
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError("title keyword must not contain a lone surrogate")
        if unicodedata.category(char) in _FORBIDDEN_UNICODE_CATEGORIES:
            raise ValueError("title keyword must not contain a control or format character")
        if char == "`":
            raise ValueError("title keyword must not contain a backtick")


def normalize_title_keywords(keywords: Sequence[str]) -> list[str]:
    """Validate and trim ``skipTitleKeywords`` (up to 20 unique casefold-distinct strings).

    Leading and trailing whitespace is trimmed; internal spaces (such as ``[skip review]``)
    are preserved. Control characters, lone surrogates, backticks, empty strings after
    trimming, items over 100 characters, lists over 20 items, and casefold duplicates raise
    ``ValueError``.
    """
    if len(keywords) > TITLE_KEYWORD_MAX_ITEMS:
        raise ValueError(f"at most {TITLE_KEYWORD_MAX_ITEMS} title keywords are allowed")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in keywords:
        _validate_characters(raw)
        trimmed = raw.strip()
        if not trimmed:
            raise ValueError("title keyword must not be empty")
        if len(trimmed) > TITLE_KEYWORD_MAX_LENGTH:
            raise ValueError(f"title keyword must be at most {TITLE_KEYWORD_MAX_LENGTH} characters")
        folded = trimmed.casefold()
        if folded in seen:
            raise ValueError("title keywords must not contain case-insensitive duplicates")
        seen.add(folded)
        normalized.append(trimmed)
    return normalized


def match_title_keyword(title: str, keywords: Sequence[str]) -> str | None:
    """Return the first configured keyword matching ``title`` case-insensitively.

    Matching uses Unicode ``casefold()`` substring search and returns the exact
    stored keyword from ``Repository.skipTitleKeywords`` (never slices of the PR title).
    """
    if not keywords or not title:
        return None
    folded_title = title.casefold()
    for keyword in keywords:
        if keyword and keyword.casefold() in folded_title:
            return keyword
    return None
