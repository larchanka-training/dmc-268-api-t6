"""Bare strings hidden from the code a RAG excerpt shows (#498, ADR 0001 §9).

A docstring, a directive or any other expression statement that is only a string is text the
model reads in unchanged repository code. Its content becomes a marker; the prefix and the
delimiters stay, so the excerpt is still a valid literal, and every line keeps its number.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from app.modules.reviews.application.ast_symbols import CommentSpan, StringSpan
from app.modules.reviews.application.rag_comments import body, replace_comment

STRING_MARKER = "[string removed]"
# The letters before the opening quote (``r``, ``b``, ``f``, ``rb``, ``u``) and the quote.
_OPENING = re.compile(r"[A-Za-z]*(?P<quote>[\"'`])")


def hide_strings(lines: Sequence[str], strings: Sequence[StringSpan]) -> list[str]:
    """``lines`` of a file (split on ``\\n``) with the content of every bare string replaced.

    The columns count UTF-8 bytes, as tree-sitter reports them. A carriage return that ends a
    line stays.
    """
    shown = list(lines)
    # From the last string back: a replacement changes the columns after it, never before.
    for string in reversed(strings):
        replace_string(shown, string)
    return shown


def hide_spans(
    lines: Sequence[str], comments: Sequence[CommentSpan], strings: Sequence[StringSpan]
) -> list[str]:
    """``lines`` with the comments and the bare strings replaced in one pass.

    A replacement changes the columns after it on its line, so the spans of both kinds go from
    the last in the file to the first, whatever their kind: a comment after a string and a block
    comment before a directive both keep the columns of what is still to come. A comment node
    and a string node never overlap.
    """
    shown = list(lines)
    spans: list[CommentSpan | StringSpan] = [*comments, *strings]
    spans.sort(key=lambda span: (span.start_line, span.start_column), reverse=True)
    for span in spans:
        if isinstance(span, CommentSpan):
            replace_comment(shown, span)
        else:
            replace_string(shown, span)
    return shown


def replace_string(shown: list[str], string: StringSpan) -> None:
    """Replace the content of one string in ``shown``; what follows it on its lines moves."""
    first = string.start_line - 1
    last = string.end_line - 1
    head, head_end = body(shown[first])
    text = head[string.start_column :].decode("utf-8")
    opening = _OPENING.match(text)
    if opening is None:
        raise ValueError(f"no string opens at line {string.start_line}")
    quote = opening["quote"]
    quote_at = opening.end() - 1
    triple = quote != "`" and text.startswith(quote * 3, quote_at)
    delimiter = quote * 3 if triple else quote
    prefix = text[:quote_at]
    before = head[: string.start_column].decode("utf-8")
    tail, tail_end = body(shown[last])
    after = tail[string.end_column :].decode("utf-8")
    head_text = before + prefix + delimiter + STRING_MARKER
    if first == last:
        shown[first] = head_text + delimiter + after + head_end
        return
    # A string closed by one quote runs over lines only through a backslash at each line end.
    continued = "" if triple or quote == "`" else "\\"
    shown[first] = head_text + continued + head_end
    for index in range(first + 1, last):
        shown[index] = continued + body(shown[index])[1]
    shown[last] = delimiter + after + tail_end
