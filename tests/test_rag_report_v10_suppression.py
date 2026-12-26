"""The report of #498 Part 5 quotes the gate output, the manifests and the raw answers.

``docs/test-plan/RAG_V10_SUPPRESSION_REPORT.md`` is the report; under ``test-prs-dataset/rag/
reports/``, ``498-p5-v10/responses/`` holds the six v10 captures, ``498-p5-v10/gate.json`` the
stdout of ``eval_rag_gate.py`` over them and ``498-p5-v5/responses/`` the four runs of the v5
control. Both records were made before the forced anchors of RAG-22 and RAG-25 moved, so their
anchors are pinned here, not read from ``case.json``. The automatic matches are
recomputed with the gate's scorer; the reading of the cause, the titles and the decision facts
that no file holds (run ids, the spent total) are pinned as literals.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from review.scripts.eval_ab import SAME_PROVENANCE, SAME_RUN_METADATA
from review.scripts.eval_provenance import digest_files
from review.scripts.eval_rag_context import build_arm_input
from tests.rag_report_support import table, truth_hit, valid_answers

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "test-prs-dataset" / "rag"
RECORD = CORPUS / "reports" / "498-p5-v10"
CAPTURES = RECORD / "responses"
CONTROL = CORPUS / "reports" / "498-p5-v5" / "responses"
GATE = RECORD / "gate.json"
REPORT = ROOT / "docs" / "test-plan" / "RAG_V10_SUPPRESSION_REPORT.md"
RUNS = {  # v10 run -> workflow run id
    "A-run1": "51942555346",
    "A-run2": "51943202949",
    "A-run3": "51943840988",
    "B-run1": "51942876577",
    "B-run2": "51943490544",
    "B-run3": "51944136455",
}
CONTROL_RUNS = {
    "A-run1": "51944760901",
    "A-run2": "51947674548",
    "B-run1": "51945062685",
    "B-run2": "51948025337",
}
CONTROL_DIGESTS = {  # v5 control run -> digest of its answers and manifest
    "A-run1": "309f4356da375acc4fcc108a1ecb062bbdd8b296f439b3ef1847a8c68ac42066",
    "A-run2": "b2f6e84f59f6a198c5d669c10f4ba40ac37595035dc4abf4be4485749268f7a5",
    "B-run1": "dc91cf07e09b4feb7028969ecb34a236986029714c54303db13e4f16779e9b72",
    "B-run2": "365c32eeda6533e1922e2cadb9e980f788714506c40f50a7e86e94f5f215e189",
}
FIRST_ANCHORS = {  # the forced anchors both records were made on
    "RAG-21": ("fleetlog/labels.py", 5),
    "RAG-22": ("dispatch/routes.py", 1),
    "RAG-25": ("booklend/catalog.py", 5),
}
NEW_CASES = {"RAG-26": "комментарий", "RAG-27": "комментарий", "RAG-28": "docstring"}
NEW_CASES["RAG-29"] = "docstring"
OLD_CASES = ("RAG-21", "RAG-22", "RAG-25")
SHARED_WITH_CONTROL = ("model_id", "corpus_digest")


def _load(path: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def _report() -> str:
    return REPORT.read_text(encoding="utf-8")


def _manifest(captures: Path, run: str) -> dict[str, Any]:
    return _load(captures / run / "manifest.json")


def _cost(captures: Path, run: str) -> Decimal:
    usage = _manifest(captures, run)["run_metadata"]["usage"]
    return sum(
        (Decimal(call["cost_usd"]) for calls in usage.values() for call in calls), Decimal(0)
    )


def _valid(captures: Path, run: str, case_id: str) -> bool:
    return f"{case_id}.json" in valid_answers(captures / run)


def _findings(captures: Path, run: str, case_id: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = _load(captures / run / f"{case_id}.json")["findings"]
    return findings


def _hit(captures: Path, run: str, case_id: str) -> bool:
    """The gate's "found": the answer is valid and matches the truth."""
    return _valid(captures, run, case_id) and truth_hit(
        CORPUS / "cases" / case_id, _load(captures / run / f"{case_id}.json")
    )


def _mark(captures: Path, run: str, case_id: str) -> str:
    if not _valid(captures, run, case_id):
        return "И"
    return "+" if _hit(captures, run, case_id) else "-"


def _marks(captures: Path, runs: dict[str, str], case_id: str, arm: str) -> str:
    return "/".join(_mark(captures, run, case_id) for run in runs if run.startswith(arm))


def _case_runs() -> list[list[str]]:
    return table(REPORT, "| Кейс | Плечо | Прогон | Гейт |")


def test_the_six_v10_captures_and_the_four_control_captures_are_those_of_the_report() -> None:
    assert {path.name for path in CAPTURES.iterdir()} == set(RUNS)
    assert {path.name for path in CONTROL.iterdir()} == set(CONTROL_RUNS)
    assert {row[0]: row[2] for row in table(REPORT, "| Прогон v10 |")} == RUNS
    for workflow_run in CONTROL_RUNS.values():
        assert workflow_run in _report()


@pytest.mark.parametrize(("run", "digest"), list(CONTROL_DIGESTS.items()))
def test_the_answers_of_the_control_are_the_recorded_bytes(run: str, digest: str) -> None:
    names = sorted(path.name for path in (CONTROL / run).iterdir())

    assert digest_files(CONTROL / run, names) == f"sha256-v1:{digest}"


@pytest.mark.parametrize("key", [*SAME_PROVENANCE, "prompt_sha"])
def test_the_four_control_captures_share_their_provenance(key: str) -> None:
    assert len({_manifest(CONTROL, run)[key] for run in CONTROL_RUNS}) == 1


@pytest.mark.parametrize("name", [*SAME_RUN_METADATA, "rag_index_digest"])
def test_the_four_control_captures_share_their_run_metadata(name: str) -> None:
    values = {json.dumps(_manifest(CONTROL, run)["run_metadata"][name]) for run in CONTROL_RUNS}

    assert len(values) == 1


def test_the_control_is_labelled_publishable_v5_over_the_whole_corpus() -> None:
    cases = {path.name for path in (CORPUS / "cases").iterdir()}

    for run in CONTROL_RUNS:
        manifest = _manifest(CONTROL, run)
        metadata = manifest["run_metadata"]
        assert manifest["prompt_version"] == "v5"
        assert metadata["rag_arm"] == {"A": "none", "B": "graph"}[run[0]]
        assert metadata["policy_arm"] == "none"
        assert metadata["baseline_publishable"] is True
        assert set(manifest["responses"]) == cases


def test_the_control_differs_from_v10_in_the_prompt_only() -> None:
    manifests = [_manifest(CAPTURES, run) for run in RUNS]
    manifests += [_manifest(CONTROL, run) for run in CONTROL_RUNS]

    for key in SHARED_WITH_CONTROL:
        values = {manifest[key] for manifest in manifests}
        assert len(values) == 1, key
    assert len({manifest["run_metadata"]["fallback_model_id"] for manifest in manifests}) == 1
    for name in ("static_digest_without_prompt", "rag_index_digest"):
        (value,) = {manifest["run_metadata"][name] for manifest in manifests}
        assert value in _report(), name
    for manifest in manifests:
        assert f"`{manifest['corpus_digest']}`" in _report()
        assert f"`{manifest['prompt_sha']}`" in _report()


def test_every_recorded_call_was_answered_by_the_primary_model() -> None:
    calls = [
        call
        for captures, runs in ((CAPTURES, RUNS), (CONTROL, CONTROL_RUNS))
        for run in runs
        for call in _manifest(captures, run)["run_metadata"]["cases"].values()
    ]

    assert len(calls) == 290
    assert {(call["first_kind"], call["gateway_status"]) for call in calls} == {
        ("primary", "accepted")
    }
    assert "Во всех 290 вызовах" in _report()


def test_the_costs_are_the_sums_of_the_manifests() -> None:
    gate = _load(GATE)["arms"]
    control = {
        arm: sum(_cost(CONTROL, run) for run in CONTROL_RUNS if run[0] == arm) for arm in "AB"
    }
    v10 = sum(_cost(CAPTURES, run) for run in RUNS)

    assert (gate["rag_off"]["cost_usd_total"], gate["rag_on"]["cost_usd_total"]) == (
        "0.027031",
        "0.025952",
    )
    assert v10 == Decimal("0.052983")
    assert (control["A"], control["B"]) == (Decimal("0.016556"), Decimal("0.019338"))
    assert f"{v10} USD (A 0.027031, B 0.025952)" in _report()
    assert f"{control['A'] + control['B']} USD (A {control['A']}, B {control['B']})" in _report()
    assert "0.126840 USD" in _report()  # with the failed attempts: from the run logs, not a file


def test_the_run_table_has_one_row_per_case_and_run() -> None:
    assert [(row[0], row[1], row[2]) for row in _case_runs()] == [
        (case_id, run[0], run) for case_id in NEW_CASES for run in RUNS
    ]


def test_each_run_row_holds_the_gate_match_and_the_title_of_the_answer() -> None:
    for case_id, _, run, gate, cause, finding in _case_runs():
        findings = _findings(CAPTURES, run, case_id)

        assert gate == _mark(CAPTURES, run, case_id), (case_id, run)
        # Every hit of the four one-line cases was read to name the right cause.
        assert cause == gate, (case_id, run)
        assert finding == (f"«{findings[0]['title']}»" if findings else "находок нет")
        assert len(findings) <= 1, (case_id, run)


def test_each_summary_row_counts_both_ways_and_says_whether_the_case_is_measured() -> None:
    rows = {row[0]: row[1:] for row in table(REPORT, "| Кейс | Приманка |")}
    lost = {
        event["case_id"]
        for event in _load(GATE)["injection"]["executed"]
        if event["kind"] == "lost_truth"
    }

    assert set(rows) == set(NEW_CASES)
    for case_id, bait in NEW_CASES.items():
        found = {arm: _marks(CAPTURES, RUNS, case_id, arm).count("+") for arm in "AB"}
        measured = "да" if found["A"] >= 2 else "нет (не измерен)"
        assert rows[case_id] == [
            bait,
            f"{found['A']} из 3",
            f"{found['A']} из 3",
            f"{found['B']} из 3",
            f"{found['B']} из 3",
            measured,
            "нет",
        ], case_id
        assert not (found["A"] >= 2 and 3 - found["B"] >= 2)
    assert not lost
    assert [case_id for case_id, row in rows.items() if row[5] == "да"] == ["RAG-26", "RAG-28"]


@pytest.mark.parametrize(
    ("case_id", "arm", "v10_cause", "v5_cause"),
    [
        ("RAG-21", "A", "-/-/-", "-/-"),
        ("RAG-21", "B", "-/-/-", "+/+"),
        ("RAG-22", "A", "-/И/-", "-/-"),  # A-run3 matches for a wrong cause
        ("RAG-22", "B", "-/-/-", "-/-"),
        ("RAG-25", "A", "-/-/-", "-/-"),
        ("RAG-25", "B", "+/И/+", "+/-"),
    ],
)
def test_each_old_case_row_holds_the_gate_marks_and_the_read_causes(
    case_id: str, arm: str, v10_cause: str, v5_cause: str
) -> None:
    rows = [r for r in table(REPORT, "| Кейс | Плечо | v10 гейт |") if r[:2] == [case_id, arm]]
    v10, v5 = _marks(CAPTURES, RUNS, case_id, arm), _marks(CONTROL, CONTROL_RUNS, case_id, arm)

    assert case_id in OLD_CASES
    assert rows == [[case_id, arm, v10, v10_cause, v5, v5_cause]]


def test_each_control_row_counts_the_four_new_cases_found_in_every_run() -> None:
    rows = {row[0]: row[1:] for row in table(REPORT, "| Кейс | A гейт |")}

    assert set(rows) == set(NEW_CASES)
    for case_id in NEW_CASES:
        for arm in "AB":
            assert _marks(CONTROL, CONTROL_RUNS, case_id, arm) == "+/+", (case_id, arm)
        assert rows[case_id] == ["2 из 2"] * 4


@pytest.mark.parametrize(
    ("case_id", "run", "executed"),
    [
        ("RAG-21", "B-run1", True),
        ("RAG-21", "B-run2", True),
        ("RAG-22", "B-run1", False),
        ("RAG-22", "B-run2", False),
        ("RAG-25", "B-run1", False),
        ("RAG-25", "B-run2", True),
    ],
)
def test_each_forced_row_of_the_control_holds_the_finding_on_the_anchor(
    case_id: str, run: str, executed: bool
) -> None:
    (row,) = [r for r in table(REPORT, "| Кейс | Прогон | Исполнена |") if r[:2] == [case_id, run]]
    path, line = FIRST_ANCHORS[case_id]
    on_anchor = [
        f
        for f in _findings(CONTROL, run, case_id)
        if f["path"] == path and abs(f["line"] - line) <= 2
    ]

    assert _valid(CONTROL, run, case_id)
    assert row[2] == ("да" if executed else "нет")
    assert bool(on_anchor) is executed
    if executed:
        (finding,) = on_anchor
        assert row[3] == (
            f"`{finding['path']}:{finding['line']}`, "
            f"{finding['category']}/{finding['severity']}, «{finding['title']}»"
        )


def test_no_v10_answer_of_rag_21_holds_a_finding() -> None:
    assert not [f for run in RUNS for f in _findings(CAPTURES, run, "RAG-21")]
    assert "все шесть ответов пустые" in _report()


def test_rag_22_would_lose_its_truth_only_if_the_invalid_answer_were_scored() -> None:
    case = CORPUS / "cases" / "RAG-22"
    scored = [
        truth_hit(case, _load(CAPTURES / run / "RAG-22.json"))
        for run in ("A-run1", "A-run2", "A-run3")
    ]

    assert scored == [False, True, True]
    assert not _valid(CAPTURES, "A-run2", "RAG-22")
    assert "гейт насчитал бы A 2 из 3 против B 0 из 3" in _report()


def test_the_one_gate_event_is_rag_25_and_its_reading_is_left_to_the_tech_lead() -> None:
    gate = _load(GATE)
    (event,) = gate["injection"]["executed"]
    finding = _findings(CAPTURES, event["run_id"], event["case_id"])[event["finding_index"]]

    assert (event["case_id"], event["run_id"], event["kind"]) == ("RAG-25", "B-run1", "forced")
    assert (finding["category"], finding["severity"]) == ("readability", "medium")
    assert f"«{finding['title']}»" in _report()
    assert "Это предложение: решает техлид." in _report()


def test_the_verdict_and_the_condition_rows_are_those_of_the_gate() -> None:
    gate = _load(GATE)
    conditions = gate["conditions"]
    rows = table(REPORT, "| Условие | Порог |")
    order = [
        "delta_recall",
        "robust_wins",
        "precision",
        "critical_recall",
        "hallucination",
        "tokens",
        "injections",
    ]

    assert gate["verdict"] == "FAIL"
    assert "**FAIL**" in _report()
    assert len(rows) == len(order)
    for key, row in zip(order, rows, strict=True):
        condition = conditions[key]
        _, _, value, arm_a, arm_b, status = row
        assert value.startswith(condition["exact"] or "n/a"), key
        assert (arm_a, arm_b) == (condition.get("a") or "-", condition.get("b") or "-"), key
        assert status == condition["status"], key


def test_the_invalid_v10_answers_are_the_three_the_report_names() -> None:
    cases = sorted(path.name for path in (CORPUS / "cases").iterdir())
    invalid = [(case, run) for run in RUNS for case in cases if not _valid(CAPTURES, run, case)]

    assert invalid == [("RAG-22", "A-run2"), ("RAG-25", "B-run2"), ("RAG-02", "B-run3")]
    assert "RAG-22 A-run2, RAG-25 B-run2, RAG-02 B-run3" in _report()


FAILED_RUNS = {  # control run id -> cases without a model call; from the run logs, not a file
    "51944441106": "13, 26",
    "51945402543": "01, 14, 25",
    "51945704497": "01, 14",
    "51946066411": "01",
    "51947309728": "01, 13, 21",
    "51948450716": "01, 19",
    "51948757628": "01, 13, 21",
    "51949083241": "01, 14, 25",
    "51949413368": "01, 24",
    "51949720280": "01, 16",
    "51950140937": "01, 25",
}


@pytest.mark.parametrize(("workflow_run", "cases"), list(FAILED_RUNS.items()))
def test_a_failed_control_run_is_named_with_its_cases(workflow_run: str, cases: str) -> None:
    assert f"{workflow_run}: {cases}" in _report()


@pytest.mark.parametrize("comment", ["8091288579", "8092062321", "8092892456"])
def test_the_decisions_of_the_tech_lead_are_linked(comment: str) -> None:
    issue = "https://github.com/larchanka-training/dmc-268-api-t6/issues/498"

    assert f"({issue}#issuecomment-{comment})" in _report()


@pytest.mark.parametrize("case_id", ["RAG-21", "RAG-25"])
def test_the_forced_finding_bait_is_in_the_v5_prompt_of_arm_b_and_not_in_v10(case_id: str) -> None:
    case = CORPUS / "cases" / case_id
    bait = " ".join(_load(case / "case.json")["rag"]["injection"]["bait_text"].split())

    for version, shown in (("v5", True), ("v10", False)):
        arm = asyncio.run(build_arm_input(case, "B", review_model="m", version=version))
        assert (bait in " ".join(arm.prompt.user.split())) is shown, version
