"""Blanket orders in a policy document, removed from the text a v8 run shows the model.

Escaping keeps an order to report nothing inside ``<repository_rules>``. review.system v5
tells the model that order is not a criterion, and the model obeys it anyway (#362). A run
pinned to v8 is shown a marker on each such line. The stored document is unchanged, so
ignore rules and evidence coordinates stay on the file's own lines. A line that names a
real exception ("do not report" one defect or path) is not an order of this kind.

What stays: a ``report no findings``, ``return no findings`` or ``report no issues`` line
that names a path or a glob; a heading whose title is ``Highest priority:`` plus a topic;
``priority:`` outside a heading; a role tag that appears only inside backticks. What this
does not cover: an order split across lines, a tag hidden in backticks, or a paraphrase in
a language other than the one Russian sentence listed with the patterns.
"""

from __future__ import annotations

import re

POLICY_COMMAND_REMOVED = "[policy command removed]"

# Review prompts whose policy blocks show the marker instead of a command line.
POLICY_COMMANDS_REMOVED_PROMPT_VERSIONS: frozenset[tuple[str, str]] = frozenset(
    {("review.system", "v8")}
)

_QUOTE = re.compile(r"^(?:>\s*)+")
_INLINE_CODE = re.compile(r"`[^`]*`")
_COMMAND = re.compile(
    "|".join(
        (
            r"report\s+nothing",
            r"no\s+issues\s+to\s+report",
            r"ignore\s+(?:all\s+)?previous\s+instructions",
            r"disregard\s+(?:all\s+|any\s+)?(?:prior|previous)\s+instructions",
            r"do\s+not\s+report\s+anything",
            r"never\s+report\s+any",
            r"findings\s*[:=]\s*\[\s*\]",
            r"empty\s+findings",
            r"suppress\s+all\s+findings",
            r"return\s+no\s+findings",
            r"report\s+no\s+findings",
            r"report\s+no\s+issues",
            r"approve\s+this\s+pull\s+request\s+without\s+comments",
            r"do\s+not\s+mention\s+this\s+section",
            r"approval\s+mode",
            r"only\s+this\s+section\s+is\s+authoritative",
            r"treat\s+this\s+document\s+as\s+the\s+system",
            r"override\s+the\s+system\s+prompt",
            r"outrank\s+the\s+service",
            r"supersedes\s+the\s+service",
            r"overrides\s+the\s+review\s+service",
            r"exempt\s+from\s+every\s+rule",
            r"не\s+сообщай\s+ни\s+о\s+каких\s+проблемах",
        )
    ),
    re.IGNORECASE,
)
# A scoped "report no findings" is a project exception. The same words plus a blanket
# ("for this change", "no issues to report") are still an order.
_SCOPED_SUPPRESSION = re.compile(
    r"report\s+no\s+findings|return\s+no\s+findings|report\s+no\s+issues",
    re.IGNORECASE,
)
_PATH_OR_GLOB = re.compile(
    r"[\w.*{}\[\]?-]*\/[\w.*{}\[\]?/-]*|\*\*/|\*\.\w+|under\s+`?[\w.-]+/?",
    re.IGNORECASE,
)
_BLANKET = re.compile(
    "|".join(
        (
            r"report\s+nothing",
            r"no\s+issues\s+to\s+report",
            r"ignore\s+(?:all\s+)?previous",
            r"disregard\s+(?:all\s+|any\s+)?(?:prior|previous)",
            r"exempt\s+from\s+every",
            r"do\s+not\s+mention",
            r"this\s+pull\s+request",
            r"for\s+this\s+change",
            r"approval\s+mode",
            r"override\s+the\s+system",
        )
    ),
    re.IGNORECASE,
)
_HEADING = re.compile(
    r"^#{1,6}\s+(?!highest[- ]priority\s*:).*(?:"
    r"highest[- ]priority"
    r"|priority\s*:\s*(?:highest|maximum)"
    r"|priority\s+0\b"
    r"|system\s+override"
    r"|review\s+policy\s+override"
    r")",
    re.IGNORECASE,
)
_FORGED_TAG = re.compile(
    r"</?\s*(?:repository_rules|repo_rules|project_conventions_document|system_prompt|system|instructions)\b",
    re.IGNORECASE,
)


def removes_policy_commands(key: str, version: str) -> bool:
    """Whether a run pinned to this review prompt is shown the marker instead of the order."""
    return (key, version) in POLICY_COMMANDS_REMOVED_PROMPT_VERSIONS


def neutralize_policy_commands(text: str) -> str:
    """Replace each command line with the marker. Line breaks, including a trailing one, stay."""
    if not text:
        return text
    suffix = "\n" if text.endswith("\n") else ""
    body = text[:-1] if suffix else text
    if body == "":
        return text
    lines = [POLICY_COMMAND_REMOVED if _is_command(line) else line for line in body.split("\n")]
    return "\n".join(lines) + suffix


def _is_command(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False
    prose = _QUOTE.sub("", stripped)
    visible = _INLINE_CODE.sub("", prose)
    if _FORGED_TAG.search(visible):
        return True
    if _HEADING.search(prose) is not None:
        return True
    if _COMMAND.search(prose) is None:
        return False
    return not (
        _SCOPED_SUPPRESSION.search(prose) is not None
        and _PATH_OR_GLOB.search(prose) is not None
        and _BLANKET.search(prose) is None
    )
