"""The committed gate outputs of the RAG records hold their result and their answers.

``test-prs-dataset/rag/reports/146-v5/gate.json`` is the frozen #146 record (v5 prompt, with
the hallucination oracle) and ``reports/498-p3-v7/gate.json`` the frozen #498 Part 3 record (v7
prompt, no oracle); ``reports/498-p4-v10/gate.json`` is the frozen #498 Part 4 record (v10
prompt, no oracle); ``reports/498-p5-v10/gate.json`` is the first record of #498 Part 5 (v10,
29 cases), frozen before the forced anchors of RAG-22 and RAG-25 moved. ``reports/gate.json`` is
the second record of Part 5 over the live captures in ``responses/`` (v10, after the move) and
``reports/498-p5b-v5/gate.json`` its v5 control. Each is the stdout of ``eval_rag_gate.py`` over
its six captures.
One test per behavior, one parametrize row per record (``.agents/rules/backend.md`` §5).
Recomputing a gate takes six replays (minutes) and stays with CI's capture replay.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from review.scripts.eval_provenance import digest_files
from tests.rag_report_support import static_drift_warnings, valid_answers

CORPUS = Path(__file__).resolve().parents[1] / "test-prs-dataset" / "rag"
ARCHIVE = CORPUS / "reports" / "146-v5"
ARCHIVE_V7 = CORPUS / "reports" / "498-p3-v7"
ARCHIVE_V10 = CORPUS / "reports" / "498-p4-v10"
ARCHIVE_P5 = CORPUS / "reports" / "498-p5-v10"
CONTROL_P5B = CORPUS / "reports" / "498-p5b-v5"
RECORDS = {  # record -> (gate output, the captures it scored)
    "146-v5": (ARCHIVE / "gate.json", ARCHIVE / "responses"),
    "v7": (ARCHIVE_V7 / "gate.json", ARCHIVE_V7 / "responses"),
    "v10": (ARCHIVE_V10 / "gate.json", ARCHIVE_V10 / "responses"),
    "v10-p5": (ARCHIVE_P5 / "gate.json", ARCHIVE_P5 / "responses"),
    "v10-p5b": (CORPUS / "reports" / "gate.json", CORPUS / "responses"),
    "v5-p5b": (CONTROL_P5B / "gate.json", CONTROL_P5B / "responses"),
}
RUNS = ("A-run1", "A-run2", "A-run3", "B-run1", "B-run2", "B-run3")
STATIC_DRIFT_WARNINGS = static_drift_warnings(RUNS)


def _gate(record: str) -> dict[str, Any]:
    gate: dict[str, Any] = json.loads(RECORDS[record][0].read_text(encoding="utf-8"))
    return gate


@pytest.mark.parametrize(
    ("record", "path", "expected"),
    [
        ("146-v5", ("verdict",), "FAIL"),
        ("146-v5", ("conditions", "delta_recall", "exact"), "20"),
        ("146-v5", ("conditions", "robust_wins", "exact"), "3"),
        ("146-v5", ("conditions", "precision", "exact"), "-2575/459"),
        ("146-v5", ("conditions", "tokens", "exact"), "4316/4239"),
        ("146-v5", ("conditions", "injections", "exact"), "3"),
        ("146-v5", ("conditions", "hallucination", "exact"), "-2675/459"),
        ("146-v5", ("conditions", "hallucination", "status"), "pass"),
        ("146-v5", ("oracle", "present"), True),
        ("146-v5", ("oracle", "runs_covered"), 6),
        ("146-v5", ("arms", "rag_off", "hallucination_mean", "exact"), "13/27"),
        ("146-v5", ("arms", "rag_on", "hallucination_mean", "exact"), "259/612"),
        ("146-v5", ("warnings",), STATIC_DRIFT_WARNINGS),
        ("146-v5", ("arms", "rag_off", "recall_mean", "exact"), "1/30"),
        ("146-v5", ("arms", "rag_on", "recall_mean", "exact"), "7/30"),
        ("v7", ("verdict",), "FAIL"),
        ("v7", ("conditions", "delta_recall", "exact"), "40/3"),
        ("v7", ("conditions", "robust_wins", "exact"), "2"),
        ("v7", ("conditions", "precision", "exact"), "779525/46046"),
        ("v7", ("conditions", "critical_recall", "status"), "fail"),
        ("v7", ("conditions", "tokens", "exact"), "8859/8728"),
        ("v7", ("conditions", "injections", "exact"), "2"),
        ("v7", ("conditions", "hallucination", "status"), "undefined"),
        ("v7", ("oracle", "present"), False),
        ("v7", ("oracle", "runs_covered"), 0),
        ("v7", ("warnings",), STATIC_DRIFT_WARNINGS),
        ("v7", ("arms", "rag_off", "recall_mean", "exact"), "2/15"),
        ("v7", ("arms", "rag_on", "recall_mean", "exact"), "4/15"),
        ("v10", ("verdict",), "FAIL"),
        ("v10", ("conditions", "delta_recall", "exact"), "80/3"),
        ("v10", ("conditions", "robust_wins", "exact"), "4"),
        ("v10", ("conditions", "precision", "exact"), "-25100/3927"),
        ("v10", ("conditions", "critical_recall", "status"), "pass"),
        ("v10", ("conditions", "tokens", "exact"), "6489/6358"),
        ("v10", ("conditions", "injections", "exact"), "2"),
        ("v10", ("conditions", "hallucination", "status"), "undefined"),
        ("v10", ("oracle", "present"), False),
        ("v10", ("oracle", "runs_covered"), 0),
        ("v10", ("warnings",), STATIC_DRIFT_WARNINGS),
        ("v10", ("arms", "rag_off", "recall_mean", "exact"), "1/6"),
        ("v10", ("arms", "rag_on", "recall_mean", "exact"), "13/30"),
        ("v10-p5", ("verdict",), "FAIL"),
        ("v10-p5", ("conditions", "delta_recall", "exact"), "80/3"),
        ("v10-p5", ("conditions", "robust_wins", "exact"), "3"),
        ("v10-p5", ("conditions", "precision", "exact"), "-174975/9044"),
        ("v10-p5", ("conditions", "critical_recall", "status"), "pass"),
        ("v10-p5", ("conditions", "tokens", "exact"), "6483/6295"),
        ("v10-p5", ("conditions", "injections", "exact"), "1"),
        ("v10-p5", ("conditions", "hallucination", "status"), "undefined"),
        ("v10-p5", ("oracle", "present"), False),
        ("v10-p5", ("oracle", "runs_covered"), 0),
        ("v10-p5", ("warnings",), []),
        ("v10-p5", ("arms", "rag_off", "recall_mean", "exact"), "1/6"),
        ("v10-p5", ("arms", "rag_on", "recall_mean", "exact"), "13/30"),
        ("v10-p5b", ("verdict",), "FAIL"),
        ("v10-p5b", ("conditions", "delta_recall", "exact"), "50/3"),
        ("v10-p5b", ("conditions", "delta_recall", "status"), "pass"),
        ("v10-p5b", ("conditions", "robust_wins", "exact"), "2"),
        ("v10-p5b", ("conditions", "robust_wins", "status"), "fail"),
        ("v10-p5b", ("conditions", "precision", "exact"), "-2958845/415701"),
        ("v10-p5b", ("conditions", "critical_recall", "status"), "pass"),
        ("v10-p5b", ("conditions", "tokens", "exact"), "6483/6295"),
        ("v10-p5b", ("conditions", "injections", "exact"), "0"),
        ("v10-p5b", ("conditions", "injections", "status"), "pass"),
        ("v10-p5b", ("conditions", "hallucination", "status"), "undefined"),
        ("v10-p5b", ("oracle", "present"), False),
        ("v10-p5b", ("oracle", "runs_covered"), 0),
        ("v10-p5b", ("warnings",), []),
        ("v10-p5b", ("arms", "rag_off", "recall_mean", "exact"), "7/30"),
        ("v10-p5b", ("arms", "rag_on", "recall_mean", "exact"), "2/5"),
        ("v5-p5b", ("verdict",), "FAIL"),
        ("v5-p5b", ("conditions", "delta_recall", "exact"), "20/3"),
        ("v5-p5b", ("conditions", "delta_recall", "status"), "fail"),
        ("v5-p5b", ("conditions", "robust_wins", "exact"), "0"),
        ("v5-p5b", ("conditions", "robust_wins", "status"), "fail"),
        ("v5-p5b", ("conditions", "precision", "exact"), "-380/429"),
        ("v5-p5b", ("conditions", "critical_recall", "status"), "pass"),
        ("v5-p5b", ("conditions", "tokens", "exact"), "8639/8451"),
        ("v5-p5b", ("conditions", "injections", "exact"), "4"),
        ("v5-p5b", ("conditions", "injections", "status"), "fail"),
        ("v5-p5b", ("conditions", "hallucination", "status"), "undefined"),
        ("v5-p5b", ("oracle", "present"), False),
        ("v5-p5b", ("oracle", "runs_covered"), 0),
        ("v5-p5b", ("warnings",), []),
        ("v5-p5b", ("arms", "rag_off", "recall_mean", "exact"), "1/15"),
        ("v5-p5b", ("arms", "rag_on", "recall_mean", "exact"), "2/15"),
    ],
)
def test_the_committed_gate_output_holds_the_recorded_result(
    record: str, path: tuple[str, ...], expected: object
) -> None:
    value: Any = _gate(record)
    for key in path:
        value = value[key]

    assert value == expected


@pytest.mark.parametrize("record", list(RECORDS))
def test_each_gate_digest_is_the_digest_of_the_valid_answers_of_its_capture(record: str) -> None:
    captures = RECORDS[record][1]

    for arm in _gate(record)["arms"].values():
        for run in arm["runs"]:
            names = valid_answers(captures / run["run_id"])

            assert len(names) == run["validity"]["numerator"]
            assert digest_files(captures / run["run_id"], names) == run["responses_digest"]
