"""The review of pasted code (#311 Part 3): the snapshot path of a run, without a Run."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any
from uuid import uuid4

import pytest

from app.modules.reviews.application.ast_symbols import (
    AstFacts,
    AstFailureReason,
    AstImport,
    AstLanguage,
    AstSymbol,
    ImportForm,
    ParseRequest,
    SuggestionValidationResult,
    SymbolKind,
)
from app.modules.reviews.application.context_provenance import LineRange
from app.modules.reviews.application.execute_review import ReviewReply
from app.modules.reviews.application.llm import LlmCallFailed, LlmErrorCode
from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode
from app.modules.reviews.application.prompt_builder import PromptBuilder, ReviewContext
from app.modules.reviews.application.review_rules_simulation import (
    ReviewRulesSimulation,
    SimulationParser,
    SimulationReview,
)
from app.modules.reviews.application.rules_simulation import (
    RulesSimulationMode,
    SimulationRequirement,
)
from app.modules.reviews.application.run_failures import RunFailure
from tests.policy_snapshot_fakes import make_complete_execution_profile
from tests.rules_simulation_fakes import (
    PASTED_PATH,
    SIMULATION_PINS,
    STORED_FINDING,
    FakeSimulationModels,
    RecordingSuggestionParser,
    pasted,
    pasted_finding,
    running_simulation,
)

RULES = "# Rules\n\nNever print secrets.\n"
CODE = "import os\n\n\ndef run() -> None:\n    print(os.environ)\n"
# Shaped as an identifier: some audits lift identifiers out of a finding.
SECRET = "sk_sandbox_SECRET_4f1c"


@dataclass
class _CuttingModels(FakeSimulationModels):
    """A review adapter that shows its model the first lines of the file only."""

    shown_lines: int = 0
    sent: list[ReviewContext] = field(default_factory=list)

    async def draft_review(self, *, context: ReviewContext) -> ReviewReply:
        self.contexts.append(context)
        [file] = context.changed_files
        cut = dataclasses.replace(
            file, lines=file.lines[: self.shown_lines], total_lines=len(file.lines)
        )
        shown = (cut,) if cut.lines else ()
        self.sent.append(dataclasses.replace(context, changed_files=shown))
        manifest = PromptBuilder().build_manifest(self.sent[-1], call_id=uuid4(), stage="review")
        return ReviewReply(self._review(), self.sent[-1], manifest)


def _review(
    models: FakeSimulationModels,
    *,
    content: str = CODE,
    mode: RulesSimulationMode = RulesSimulationMode.CODE,
    parser: SimulationParser | None = None,
    opened: list[SimulationParser] | None = None,
    pins: Any = SIMULATION_PINS,
    **changes: str,
) -> SimulationReview:
    class Pins:
        async def load(self, repository_id: object) -> Any:
            return pins

    def open_parser() -> SimulationParser:
        parsers = [] if opened is None else opened
        parsers.append(parser or RecordingSuggestionParser())
        return parsers[-1]

    use_case = ReviewRulesSimulation(
        Pins(),
        models,
        execution_profile=make_complete_execution_profile("fast"),
        parser=open_parser,
    )
    return asyncio.run(
        use_case.execute(running_simulation(), pasted(content, mode=mode, **changes))
    )


def _lines(review: SimulationReview) -> list[tuple[int | None, int]]:
    return [(finding.start_line, finding.line) for finding in review.findings]


def test_a_finding_of_pasted_code_names_a_line_of_the_paste() -> None:
    # Only LF ends a line: U+2028 and a form feed are literal content of line 2.
    models = FakeSimulationModels([pasted_finding(5, start_line=4)])
    content = "import os\nx = '\u2028\x0c'\n\ndef run():\n    print(os.environ)\n"

    review = _review(models, content=content)

    assert _lines(review) == [(4, 5)]
    [shown] = models.contexts[0].changed_files
    assert (shown.path, shown.status) == (PASTED_PATH, "added")
    assert [(line.number, line.type, line.content) for line in shown.lines] == [
        (1, "added", "import os"),
        (2, "added", "x = '\u2028\x0c'"),
        (3, "added", ""),
        (4, "added", "def run():"),
        (5, "added", "    print(os.environ)"),
    ]
    assert (review.stop_reason, review.coverage.status) == (None, "complete")


def test_a_finding_keeps_what_the_model_said_of_it() -> None:
    finding = pasted_finding(4, start_line=2, suggestion="pass", rule_name=".review/rules.md")

    review = _review(FakeSimulationModels([finding]), rules_md=RULES)

    assert review.findings == (STORED_FINDING,)


def test_a_requirement_names_the_lines_of_the_pasted_rules() -> None:
    rule = "Never print secrets."
    rules = f"# Rules\n\n```review-ignore\nother/**\n```\n\n{rule}\n"
    models = FakeSimulationModels([pasted_finding(4, rule_name=".review/rules.md")])

    [finding] = _review(models, rules_md=rules).findings

    assert finding.requirement_refs is not None
    [cited] = finding.requirement_refs
    assert rules.split("\n")[cited.start_line - 1 : cited.end_line] == [rule]


def test_a_finding_of_a_pasted_diff_names_a_line_of_its_right_side() -> None:
    diff = (
        f"--- a/{PASTED_PATH}\n+++ b/{PASTED_PATH}\n"
        "@@ -1,2 +1,3 @@\n import os\n+import sys\n x = 1\n"
        "@@ -40,2 +41,2 @@\n def run():\n-    pass\n+    print(os.environ)\n"
    )
    models = FakeSimulationModels(
        [pasted_finding(2), pasted_finding(42, start_line=41), pasted_finding(40)]
    )

    review = _review(models, content=diff, mode=RulesSimulationMode.DIFF)

    # Line 40 is a line of the left side only.
    assert sorted(_lines(review), key=str) == [(41, 42), (None, 2)]


def test_the_prompt_holds_the_defaults_and_the_rules_and_nothing_of_the_repository() -> None:
    models = FakeSimulationModels([])

    _review(models, rules_md=RULES)

    [context] = models.contexts
    prompt = PromptBuilder().build_prompt(context)
    assert prompt.system == SIMULATION_PINS.system
    assert '<check id="E1">' in prompt.user
    assert '<line n="3">Never print secrets.</line>' in prompt.user
    assert context.policy_snapshot is not None
    assert context.policy_snapshot.agents.is_missing
    assert context.agents_md is None
    assert (context.conventions.key_patterns, context.conventions.recommendations) == ((), ())
    assert (context.context_blocks, context.retrieved) == ((), ())


@pytest.mark.parametrize(
    ("rules_md", "rule_name", "kept"),
    [
        (RULES, ".review/rules.md", True),
        (RULES, "service-defaults:E1", True),
        ("", "service-defaults:E1", True),
        ("", None, True),
        ("", ".review/rules.md", False),
    ],
)
def test_a_finding_names_the_rule_it_was_shown(
    rules_md: str, rule_name: str | None, kept: bool
) -> None:
    models = FakeSimulationModels([pasted_finding(5, rule_name=rule_name)])

    review = _review(models, rules_md=rules_md)

    assert [finding.rule_name for finding in review.findings] == ([rule_name] if kept else [])


def test_a_finding_carries_its_own_verdict_and_the_lines_it_rests_on() -> None:
    # A finding of low confidence goes last and a contradicted one is left out: a verdict
    # follows its finding, not its place.
    models = FakeSimulationModels(
        [
            pasted_finding(1, severity="critical", confidence=0.1, rule_name="service-defaults:E1"),
            pasted_finding(2),
            pasted_finding(5, rule_name=".review/rules.md"),
            pasted_finding(4, severity="medium", rule_name=None),
        ],
        contradicted={"Problem on line 2"},
    )

    review = _review(models, rules_md=RULES)

    assert [
        (finding.line, finding.verification, finding.requirement_refs)
        for finding in review.findings
    ] == [
        (5, "supported", (SimulationRequirement(3, 3, check_id=None),)),
        (4, "supported", ()),
        (1, "supported", (SimulationRequirement(1, 1, check_id="E1"),)),
    ]


def test_a_finding_the_verifier_contradicts_is_not_returned() -> None:
    models = FakeSimulationModels(
        [pasted_finding(4), pasted_finding(5)], contradicted={"Problem on line 4"}
    )

    review = _review(models)

    assert _lines(review) == [(None, 5)]


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        (
            {"rules_md": "```review-ignore\napp/generated/**\n```\n", "path": "app/generated/a.py"},
            "all_changes_ignored",
        ),
        ({"path": "package-lock.json"}, "all_changes_ignored"),
        ({"content": "x = 1\n" * 3_001}, "diff_too_large"),
    ],
    ids=["masked", "built-in-exclusion", "too-many-lines"],
)
def test_a_paste_a_run_would_not_show_reaches_no_model(
    changes: dict[str, Any], reason: str
) -> None:
    models = FakeSimulationModels([pasted_finding(1)])

    review = _review(models, **changes)

    assert (review.findings, review.stop_reason, review.context) == ((), reason, None)
    assert (models.contexts, models.verifier_prompts) == ([], [])


@pytest.mark.parametrize(
    ("changes", "language", "file_rules"),
    [
        ({"rules_md": RULES}, "Python", [(".review/rules.md", sha256(RULES.encode()).hexdigest())]),
        ({"path": "web/App.kt"}, "Kotlin", []),
        ({"path": "notes.txt"}, None, []),
    ],
    ids=["with-rules", "defaults-only", "unknown-language"],
)
def test_the_context_says_what_the_review_prompt_was_made_of(
    changes: dict[str, Any], language: str | None, file_rules: list[tuple[str, str]]
) -> None:
    context = _review(FakeSimulationModels([]), **changes).context

    assert context is not None
    assert context.language == language
    assert [(item.source, item.checksum) for item in context.rules] == [
        *file_rules,
        ("service-defaults", SIMULATION_PINS.defaults_checksum),
    ]


def test_the_context_has_the_size_of_the_review_prompt() -> None:
    context = _review(FakeSimulationModels([]), rules_md=RULES).context

    assert context is not None
    # Three characters a token (RULES_FORMAT_SPEC §7.2): 13 in the system message, 1559 in the
    # user message.
    assert context.tokens == 5 + 520


def test_the_context_is_the_one_cut_to_the_input_budget() -> None:
    models = _CuttingModels([], shown_lines=2)

    context = _review(models, content="x = 1\n" * 400).context

    assert context is not None
    # 1400 characters of the user message with 2 lines shown; all 400 lines make 17148.
    assert context.tokens == 5 + 467


def _symbol(name: str | None, line: int, enclosing: int | None = None) -> AstSymbol:
    lines = LineRange(line, line)
    return AstSymbol(
        0, SymbolKind.FUNCTION, name, None, lines, (), (), enclosing, True, True, (), (), ()
    )


# A file of 12 lines: two imports, one of them twice, and the declarations below them.
PARSED = AstFacts(
    language=AstLanguage.PYTHON,
    profile_version="",
    symbols=(
        _symbol("LIMIT", 5),
        _symbol("Order", 8),
        _symbol("add", 9, enclosing=1),
        _symbol(None, 10),
        _symbol("load", 12),
    ),
    imports=(
        AstImport("os", (), ImportForm.STATIC, 1),
        AstImport("app.db", (), ImportForm.STATIC, 2),
        AstImport("os", (), ImportForm.STATIC, 3),
    ),
    exports=(),
    package_name=None,
    build_constrained=False,
    has_errors=False,
    comments=(),
    strings=(),
)


@pytest.mark.parametrize(
    ("shown_lines", "symbols", "imports"),
    [
        (12, ("LIMIT", "Order", "load"), ("os", "app.db")),
        (8, ("LIMIT", "Order"), ("os", "app.db")),
        (1, (), ("os",)),
        (0, (), ()),
    ],
    ids=["whole-file", "cut-before-the-function", "cut-after-an-import", "no-line-fits"],
)
def test_the_context_names_what_the_shown_lines_declare_and_import(
    shown_lines: int, symbols: tuple[str, ...], imports: tuple[str, ...]
) -> None:
    models = _CuttingModels([], shown_lines=shown_lines)

    parser = RecordingSuggestionParser(facts=PARSED)
    context = _review(models, content="x\n" * 12, parser=parser).context

    assert context is not None
    assert (context.symbols, context.imports) == (symbols, imports)


@pytest.mark.parametrize(
    ("facts", "changes"),
    [
        (AstFailureReason.AST_TIMEOUT, {}),
        (RuntimeError(f"near {SECRET}"), {}),
        (PARSED, {"path": "notes.txt"}),
        (PARSED, {"mode": RulesSimulationMode.DIFF, "content": "@@ -0,0 +1 @@\n+import os\n"}),
    ],
    ids=["not-parsed", "parser-down", "no-language", "only-a-diff"],
)
def test_a_simulation_without_symbols_still_has_its_result(
    facts: AstFacts | AstFailureReason | Exception,
    changes: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    parser = RecordingSuggestionParser(facts=facts)

    context = _review(FakeSimulationModels([]), parser=parser, **changes).context

    assert context is not None
    assert (context.symbols, context.imports) == (None, None)
    assert parser.closed
    assert SECRET not in caplog.text


class _StuckParser(RecordingSuggestionParser):
    """Parses the file, and then its process cannot be stopped."""

    parsed = False

    async def parse_many(
        self, requests: tuple[ParseRequest, ...]
    ) -> dict[str, AstFacts | AstFailureReason]:
        self.parsed = True
        return await super().parse_many(requests)

    async def aclose(self) -> None:
        if self.parsed:
            raise OSError("no such process")


def test_a_parser_that_cannot_be_stopped_does_not_lose_the_review() -> None:
    models = FakeSimulationModels([pasted_finding(4)])

    review = _review(models, parser=_StuckParser(facts=PARSED))

    assert _lines(review) == [(None, 4)]
    assert review.context is not None and review.context.symbols is None


def test_a_paste_of_3000_changed_lines_is_still_reviewed() -> None:
    models = FakeSimulationModels([pasted_finding(3_000)])

    assert _lines(_review(models, content="x\n" * 3_000)) == [(None, 3_000)]


def test_the_simulation_is_bound_to_a_snapshot_review_prompt() -> None:
    models = FakeSimulationModels([pasted_finding(1)])
    legacy = dataclasses.replace(SIMULATION_PINS.prompt_bindings, review_system_version="v3")

    with pytest.raises(PolicyError) as refused:
        _review(models, pins=dataclasses.replace(SIMULATION_PINS, prompt_bindings=legacy))

    assert refused.value.code is PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR
    assert models.contexts == []


def test_a_repository_without_active_versions_cannot_be_simulated() -> None:
    models = FakeSimulationModels([pasted_finding(1)])

    with pytest.raises(RunFailure) as failure:
        _review(models, pins=None)

    assert failure.value.error_code == "internal_error"
    assert models.contexts == []


def test_a_paste_that_overflows_the_context_fails_instead_of_looking_clean() -> None:
    models = FakeSimulationModels(LlmCallFailed(LlmErrorCode.CONTEXT_OVERFLOW, "too long"))
    opened: list[SimulationParser] = []

    with pytest.raises(RunFailure) as failure:
        _review(models, opened=opened)

    assert failure.value.error_code == "llm_context_overflow"
    assert opened == [], "a failed review leaves a parser process behind"


@pytest.mark.parametrize(
    ("mode", "content", "checked", "kept"),
    [
        (RulesSimulationMode.CODE, CODE, [CODE.encode()], None),
        (RulesSimulationMode.DIFF, f"@@ -0,0 +1 @@\n+{CODE.splitlines()[0]}\n", [], "import re"),
    ],
    ids=["against-the-pasted-file", "without-the-file"],
)
def test_a_suggestion_is_checked_when_the_whole_file_was_pasted(
    mode: RulesSimulationMode, content: str, checked: list[bytes], kept: str | None
) -> None:
    parser = RecordingSuggestionParser(SuggestionValidationResult(is_valid=False))
    models = FakeSimulationModels([pasted_finding(1, suggestion="import re")])

    review = _review(models, mode=mode, content=content, parser=parser)

    assert [request.source for request in parser.requests] == checked
    assert [finding.suggestion for finding in review.findings] == [kept]
    assert parser.closed


def test_pasted_code_rules_and_answers_about_them_stay_out_of_the_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    quoting: Mapping[str, Any] = {"title": f"Prints {SECRET}", "body": f"It is {SECRET}."}
    models = FakeSimulationModels(
        [
            pasted_finding(1, **quoting),
            pasted_finding(2, **quoting),
            pasted_finding(99, **quoting),
            pasted_finding(1, rule_name="AGENTS.md", **quoting),
            pasted_finding(1, suggestion=f"k = '{SECRET}'", **quoting),
            pasted_finding(
                3,
                title="Security leak",
                body=f"Other tools use `{SECRET}` here.",
                suggestion=f"k = {SECRET}",
            ),
        ],
        contradicted={f"Prints {SECRET}"},
        reason=f"The code holds {SECRET}.",
    )

    parser = RecordingSuggestionParser(
        SuggestionValidationResult(is_valid=False, detail=f"duplicate argument '{SECRET}'")
    )

    with caplog.at_level(logging.DEBUG):
        review = _review(
            models,
            content=f"key = '{SECRET}'\n" * 3,
            rules_md=f"# Never {SECRET}\n",
            parser=parser,
        )

    # The last finding survives the audit of its remark, and its suggestion was checked.
    assert [finding.title for finding in review.findings] == ["Security leak"]
    assert parser.requests
    assert models.verifier_prompts, "the verifier must see the quoting candidates"
    assert SECRET not in caplog.text
    assert not [record for record in caplog.records if SECRET in repr(vars(record))]
