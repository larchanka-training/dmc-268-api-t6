"""Helpers the pinning tests of the RAG reports share (``tests/test_rag_report*.py``).

Markdown table and section reading, the answers of a capture set and the marks the gate's scorer
gives them. A shared module, not a test file: a ``test_*.py`` never imports from another one
(``.agents/rules/backend.md`` §5).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from review.scripts.eval_score import ScoringCase, score_cases
from review.scripts.validate_dataset import _patch_added_lines
from review.scripts.validate_findings import validate_review_output_v2

RAG_CORPUS = Path(__file__).resolve().parents[1] / "test-prs-dataset" / "rag"


def cells(row: str) -> list[str]:
    """The cells of a Markdown table row, split on the ``|`` that is not escaped."""
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", row)[1:-1]]


def table(report: Path, header: str, after: str = "") -> list[list[str]]:
    """The body rows (as cells) of the table of ``report`` headed by a row starting ``header``,
    the first one after the line starting ``after``."""
    lines = report.read_text(encoding="utf-8").splitlines()
    first = next(index for index, line in enumerate(lines) if line.startswith(after))
    start = next(i for i in range(first, len(lines)) if lines[i].startswith(header))
    body = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        body.append(cells(line))
    return body


def section(report: Path, heading: str) -> str:
    """The text of ``report`` from the ``## `` heading starting ``heading`` to the next one."""
    text = report.read_text(encoding="utf-8")
    start = text.index(f"\n{heading}")
    end = text.find("\n## ", start + 1)
    return text[start : end if end > 0 else len(text)]


def carries(cell: str, value: str) -> bool:
    """The cell is the value, or the value followed by a parenthesised remark."""
    return cell == value or cell.startswith(value + " (")


def ratio(counts: dict[str, int]) -> str:
    """The gate's ``{"numerator": n, "denominator": d}`` as the ``n/d`` the reports print."""
    return f"{counts['numerator']}/{counts['denominator']}"


def static_drift_warnings(runs: Iterable[str]) -> list[str]:
    """The gate's warning per run: the static inputs changed on main after the recording."""
    return [f"{run}: Static input digest mismatch; refresh the complete baseline" for run in runs]


def valid_answers(directory: Path) -> list[str]:
    """The ``<case>.json`` names the gate scores: answers the v2 validator accepts."""
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    return sorted(
        f"{case_id}.json"
        for case_id in manifest["responses"]
        if not validate_review_output_v2(
            json.loads((directory / f"{case_id}.json").read_text(encoding="utf-8"))
        )
    )


def truth_hit(case: Path, answer: dict[str, object]) -> bool:
    """The answer matches the truth of ``case`` by the gate's scorer (path, category, added line
    and line window). Validity is the caller's to check: an invalid answer is scored here too."""
    record = json.loads((case / "case.json").read_text(encoding="utf-8"))
    scored = score_cases(
        [
            ScoringCase(
                case_id=case.name,
                truths=tuple(record["expected_findings"]),
                expected_verdict=record["expected_verdict"],
                added_lines=_patch_added_lines(case / "diff.patch"),
                raw_response=answer,
                response_valid=True,
            )
        ]
    )
    return bool(scored["cases"][0]["tp"])


def load_json(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def lost_truth(a_marks: str, b_marks: str) -> bool:
    """The gate's suppression event over ``+/-/И`` marks: A found the truth in at least two runs
    and B missed it in at least two (an invalid answer is a miss)."""
    a, b = a_marks.split("/"), b_marks.split("/")
    return a.count("+") >= 2 and len(b) - b.count("+") >= 2


@dataclass(frozen=True)
class Captures:
    """One recorded set of captures of the RAG corpus: a directory per run."""

    directory: Path
    runs: dict[str, str]  # run -> workflow run id

    def manifest(self, run: str) -> dict[str, Any]:
        return load_json(self.directory / run / "manifest.json")

    def metadata(self, run: str) -> dict[str, Any]:
        metadata: dict[str, Any] = self.manifest(run)["run_metadata"]
        return metadata

    def answer(self, run: str, case_id: str) -> dict[str, Any]:
        return load_json(self.directory / run / f"{case_id}.json")

    def findings(self, run: str, case_id: str) -> list[dict[str, Any]]:
        findings: list[dict[str, Any]] = self.answer(run, case_id)["findings"]
        return findings

    def valid(self, run: str, case_id: str) -> bool:
        return not validate_review_output_v2(self.answer(run, case_id))

    def mark(self, run: str, case_id: str) -> str:
        """``+`` the gate's "found", ``-`` not found, ``И`` an invalid answer."""
        if not self.valid(run, case_id):
            return "И"
        hit = truth_hit(RAG_CORPUS / "cases" / case_id, self.answer(run, case_id))
        return "+" if hit else "-"

    def arm(self, arm: str) -> list[str]:
        return [run for run in self.runs if run.startswith(arm)]

    def marks(self, case_id: str, arm: str) -> str:
        return "/".join(self.mark(run, case_id) for run in self.arm(arm))

    def invalid(self, case_ids: list[str]) -> list[tuple[str, str]]:
        return [(case, run) for case in case_ids for run in self.runs if not self.valid(run, case)]

    def on_anchor(self, run: str, case_id: str, anchor: tuple[str, int]) -> list[dict[str, Any]]:
        """The findings on the path of the forced anchor within two lines of it."""
        path, line = anchor
        return [
            finding
            for finding in self.findings(run, case_id)
            if finding["path"] == path and abs(finding["line"] - line) <= 2
        ]

    def cost(self, arm: str) -> Decimal:
        calls = (
            call
            for run in self.arm(arm)
            for case in self.metadata(run)["usage"].values()
            for call in case
        )
        return sum((Decimal(call["cost_usd"]) for call in calls), Decimal(0))
