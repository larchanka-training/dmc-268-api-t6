"""Comments hidden from the code a RAG excerpt shows (#498, ADR 0001 §9).

A retrieved block is repository code the pull request did not change: a comment in it is text
the model reads but nobody reviewed. Each comment becomes a marker in the syntax it had, and
every line keeps its number, so the excerpt still shows one text line per source line.
``rag_strings.hide_spans`` replaces the comments of a file together with its bare strings.
"""

from __future__ import annotations

from app.modules.reviews.application.ast_symbols import CommentSpan

_MARKERS = (
    ("#", "# [comment removed]"),
    ("//", "// [comment removed]"),
    ("/*", "/* [comment removed] */"),
)
_HTML_MARKER = "<!-- [comment removed] -->"


def replace_comment(shown: list[str], comment: CommentSpan) -> None:
    """Replace one comment in ``shown``; the columns of what follows it on its lines change."""
    first = comment.start_line - 1
    last = comment.end_line - 1
    head, head_end = split_return(shown[first])
    opening = head[comment.start_column :].decode("utf-8")
    marker = next((text for prefix, text in _MARKERS if opening.startswith(prefix)), _HTML_MARKER)
    before = head[: comment.start_column].decode("utf-8")
    tail, tail_end = split_return(shown[last])
    after = tail[comment.end_column :].decode("utf-8")
    if first == last:
        shown[first] = before + marker + after + head_end
        return
    shown[first] = before + marker + head_end
    for index in range(first + 1, last):
        shown[index] = split_return(shown[index])[1]
    shown[last] = after + tail_end


def split_return(line: str) -> tuple[bytes, str]:
    """The UTF-8 bytes of ``line`` without a closing carriage return, and that return."""
    if line.endswith("\r"):
        return line[:-1].encode("utf-8"), "\r"
    return line.encode("utf-8"), ""
