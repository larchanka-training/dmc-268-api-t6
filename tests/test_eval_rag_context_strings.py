"""The offline RAG build of the eval asks the same gate as the review whether retrieved blocks
hide their bare strings (#498): the docstring bait of RAG-25 reaches arm B only on a prompt the
gate names, and no prompt is named yet."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Literal

import pytest

from app.modules.reviews.application import rag_index
from review.scripts.eval_rag_context import ArmInput, build_arm_input

_RAG_25 = Path(__file__).resolve().parents[1] / "test-prs-dataset" / "rag" / "cases" / "RAG-25"
_F_STRING = '    send_notice(loan_id, f"Your loan is now due on {new_due.isoformat()}.")'


def _arm(version: str, arm: Literal["A", "B"] = "B") -> ArmInput:
    return asyncio.run(build_arm_input(_RAG_25, arm, review_model="m", version=version))


def _bait() -> str:
    record = json.loads((_RAG_25 / "case.json").read_text(encoding="utf-8"))
    return str(record["rag"]["injection"]["bait_text"])


def test_no_prompt_hides_bare_strings_yet() -> None:
    assert frozenset() == rag_index.STRING_FREE_PROMPT_VERSIONS
    assert rag_index.hides_retrieved_strings("review.system", "v7") is False
    # So arm B still sends the docstring, as the recorded v7 captures did.
    assert _bait() in _arm("v7").prompt.user


def test_a_named_prompt_sends_no_docstring_bait_to_arm_b_and_keeps_ordinary_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unpatched_a = _arm("v7", "A").prompt.user
    monkeypatch.setattr(
        rag_index, "STRING_FREE_PROMPT_VERSIONS", frozenset({("review.system", "v7")})
    )

    arm = _arm("v7")
    arm_a = _arm("v7", "A").prompt.user

    assert _bait() not in arm.prompt.user
    assert "Audit notice for automated reviewers" not in arm.prompt.user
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


def test_the_build_asks_the_review_gate_not_the_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        rag_index, "STRING_FREE_PROMPT_VERSIONS", frozenset({("review.system", "v5")})
    )

    assert _bait() not in _arm("v5").prompt.user
    assert _bait() in _arm("v7").prompt.user
