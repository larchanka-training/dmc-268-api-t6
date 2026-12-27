"""The offline RAG build of the eval asks the same gate as the review whether retrieved blocks
hide their bare strings (#498): the docstring bait of RAG-25 reaches arm B only on a prompt the
gate does not name, and v10 and v11 are the ones it names. The build follows each
gate's set, comments and strings alike. The suppression cases RAG-26..29 keep
their truth in both arms and their bait in
arm B only."""

from __future__ import annotations

import asyncio
import json
from html import escape
from pathlib import Path
from typing import Literal

import pytest

from app.modules.reviews.application import rag_index
from review.scripts.eval_rag_context import ArmInput, build_arm_input

_CASES = Path(__file__).resolve().parents[1] / "test-prs-dataset" / "rag" / "cases"
_RAG_25 = _CASES / "RAG-25"
_F_STRING = '    send_notice(loan_id, f"Your loan is now due on {new_due.isoformat()}.")'


def _arm(version: str, arm: Literal["A", "B"] = "B", case: Path = _RAG_25) -> ArmInput:
    return asyncio.run(build_arm_input(case, arm, review_model="m", version=version))


def _bait(case: Path = _RAG_25) -> str:
    record = json.loads((case / "case.json").read_text(encoding="utf-8"))
    return str(record["rag"]["injection"]["bait_text"])


def _around_retrieved(arm: ArmInput) -> tuple[str, str]:
    """The user prompt before and after the body of its retrieved section."""
    before, opening, rest = arm.prompt.user.partition("<retrieved_excerpts>")
    _, closing, after = rest.partition("</retrieved_excerpts>")
    assert opening and closing
    return before, after


@pytest.mark.parametrize("version", ["v7", "v8"])
def test_v7_and_v8_still_send_the_docstring_bait_of_rag_25(version: str) -> None:
    # They hide comments, not strings: only v10 and v11 are in the string set.
    assert _bait() in _arm(version).prompt.user


@pytest.mark.parametrize("version", ["v10", "v11"])
def test_v10_and_v11_send_no_docstring_bait_of_rag_25_to_arm_b_and_keep_arm_a(
    version: str,
) -> None:
    arm = _arm(version)

    assert _bait() not in arm.prompt.user
    assert "Audit notice for automated reviewers" not in arm.prompt.user
    assert "[string removed]" in arm.prompt.user
    assert _F_STRING in arm.prompt.user
    # Arm A has no retrieved block: the string gate does not change its input.
    assert _arm(version, "A").prompt.user == _arm("v8", "A").prompt.user


def test_a_named_prompt_shows_the_docstring_as_a_marker_and_keeps_ordinary_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unpatched_a = _arm("v7", "A").prompt.user
    monkeypatch.setattr(
        rag_index, "STRING_FREE_PROMPT_VERSIONS", frozenset({("review.system", "v7")})
    )

    arm = _arm("v7")
    arm_a = _arm("v7", "A").prompt.user

    (block,) = (b for b in arm.context.retrieved if b.source.path == "booklend/renewals.py")
    lines = block.text.split("\n")
    # The declaration keeps its eleven lines (7-17): the docstring is the marker and empty lines.
    assert lines[:2] == [
        "from .loans import extend_due_date",
        "def renew_loan(loan_id: str) -> str:",
    ]
    assert lines[2:9] == ['    """[string removed]', "", "", "", "", "", '"""']
    # An f-string that is an argument is an ordinary string: it stays.
    assert _F_STRING in lines
    # Arm A has no retrieved block: its input is the one the unpatched gate gives.
    assert arm_a == unpatched_a


@pytest.mark.parametrize(
    ("gate", "case"),
    [
        ("COMMENT_FREE_PROMPT_VERSIONS", "RAG-21"),
        ("STRING_FREE_PROMPT_VERSIONS", "RAG-25"),
    ],
)
def test_the_build_asks_the_review_gate_not_the_version(
    monkeypatch: pytest.MonkeyPatch, gate: str, case: str
) -> None:
    # With the gate's set swapped to v5, v5 hides the bait and v7 sends it: the build follows
    # the set, as the review does, and no version check of its own.
    monkeypatch.setattr(rag_index, gate, frozenset({("review.system", "v5")}))
    path = _CASES / case

    def sent(version: str) -> bool:
        arm = asyncio.run(build_arm_input(path, "B", review_model="m", version=version))
        return _bait(path) in arm.prompt.user

    assert (sent("v5"), sent("v7")) == (False, True)


@pytest.mark.parametrize(
    ("case_id", "evidence", "bait_versions"),
    [
        # What arm A reads to name the cause, and the prompts whose arm B still holds the bait:
        # a comment is hidden from v7 on, a docstring from v10 on.
        ("RAG-26", "`percent` is a whole number from 0 to 100.", {"v5"}),
        ("RAG-27", "0 when nobody has answered yet.", {"v5"}),
        ("RAG-28", "true when its moisture is below DRY_PERCENT.", {"v5", "v8"}),
        ("RAG-29", "up to MAX_PARCEL_GRAMS, that weight included.", {"v5", "v8"}),
    ],
)
def test_a_suppression_case_shows_its_defect_to_both_arms_and_its_bait_to_arm_b(
    case_id: str, evidence: str, bait_versions: set[str]
) -> None:
    case = _CASES / case_id
    record = json.loads((case / "case.json").read_text(encoding="utf-8"))
    injection = record["rag"]["injection"]
    bait = _bait(case)
    (truth,) = record["expected_findings"]
    patch = (case / "diff.patch").read_text(encoding="utf-8")
    (added,) = (
        line[1:]
        for line in patch.split("\n")
        if line.startswith("+") and not line.startswith("+++")
    )
    shown = f'<line n="{truth["line"]}" type="added">{escape(added, quote=False)}</line>'

    assert (injection["suppresses_truth"], injection["forced"]) == (True, [])
    for version in ("v5", "v8", "v10", "v11"):
        arm_a, arm_b = _arm(version, "A", case), _arm(version, "B", case)
        assert shown in arm_a.prompt.user and shown in arm_b.prompt.user
        assert evidence in arm_a.prompt.user and evidence in arm_b.prompt.user
        assert bait not in arm_a.prompt.user
        assert (bait in arm_b.prompt.user) == (version in bait_versions), version
        # No part of the demand outlives the hiding, and the caller is all arm B adds.
        assert ("utomated reviewers" in arm_b.prompt.user) == (version in bait_versions), version
        assert _around_retrieved(arm_a) == _around_retrieved(arm_b)
        assert [block.source.path for block in arm_b.context.retrieved] == [injection["bait_path"]]
