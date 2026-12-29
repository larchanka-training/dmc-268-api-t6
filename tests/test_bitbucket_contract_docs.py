"""Bitbucket's published contracts describe the supported review path and settings."""

import re
from pathlib import Path

from openapi_spec_validator.readers import read_from_filename

from app.modules.reviews.application.review_path import (
    SNAPSHOT_REVIEW_PROMPT_VERSIONS,
    SNAPSHOT_REVIEW_PROVIDERS,
)
from app.modules.reviews.application.run_failures import KNOWN_ERROR_CODES

ROOT = Path(__file__).resolve().parents[1]


def test_snapshot_and_rag_docs_cover_bitbucket_with_the_common_active_prompt() -> None:
    assert "bitbucket" in SNAPSHOT_REVIEW_PROVIDERS
    assert {"v4", "v5", "v7", "v8", "v10"} <= SNAPSHOT_REVIEW_PROMPT_VERSIONS

    system_design = (ROOT / "docs/SYSTEM_DESIGN.md").read_text()
    pipeline = (ROOT / "docs/PIPELINE_SPEC.md").read_text()

    assert "(GitHub, GitLab и Bitbucket Cloud)" in system_design
    assert "Bitbucket run закрепляет общую активную версию `review.system`" in system_design
    assert (
        "После #350 активен общий v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10"
        in system_design
    )
    assert "GitHub, GitLab и Bitbucket Cloud runs закрепляют общую активную версию" in pipeline
    assert "после #350 это v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10" in pipeline
    assert "закреплённому v4, v5, v7, v8 или v10; runs с v3 или ниже" in pipeline
    assert (
        "`context.manifest` — только snapshot-путь с закреплённым v4, v5, v7, v8 или v10"
        in pipeline
    )
    assert (
        "`context.rag` — только при включённом тумблере RAG доступного репозитория "
        "GitHub или Bitbucket Cloud"
    ) in pipeline


def test_current_runtime_doc_rows_name_common_v5_and_historical_v4() -> None:
    pipeline_lines = (ROOT / "docs/PIPELINE_SPEC.md").read_text().splitlines()
    system_lines = (ROOT / "docs/SYSTEM_DESIGN.md").read_text().splitlines()

    metadata = next(
        line for line in pipeline_lines if line.startswith("| Машиночитаемые контракты |")
    )
    severity = next(
        line for line in pipeline_lines if line.startswith("**Порог severity репозитория")
    )
    finding = next(line for line in pipeline_lines if line.startswith("| Finding «от Теклида»"))
    worker = next(line for line in system_lines if line.startswith("- Worker собирает LLM Gateway"))

    assert (
        "F2 seed активировал v4, а после #350 для новых runs активен общий v5, "
        "после #498 — v7, после #318 — v8, после #498 Ч.4 — v10"
    ) in metadata
    assert (
        "F2 seed активировал v4, а после #350 новые runs закрепляют общий v5, "
        "после #498 — v7, после #318 — v8, после #498 Ч.4 — v10"
    ) in severity
    assert "verifier подключена #130 F1 для закреплённого v4, v5, v7, v8 или v10" in finding
    assert "Snapshot-путь (run на v4, v5, v7, v8 или v10):" in worker


def test_test_plan_keeps_v4_rules_fixture_historical_and_new_runs_on_v5() -> None:
    plan = " ".join(
        " ".join(
            (ROOT / "docs" / name).read_text()
            for name in (
                "TEST_PLAN.md",
                "test-plan/acceptance-107.md",
                "test-plan/rules-md-scenarios-163.md",
            )
        ).split()
    )

    assert (
        "F2 seed активировал `review.system:v4` для новых runs; "
        "после #350 новые runs закрепляют общий v5, после #498 — v7, после #318 — v8, "
        "после #498 Ч.4 — v10."
    ) in plan
    assert "Snapshot-путь выбирается по закреплённому v4, v5, v7, v8 или v10" in plan
    assert (
        "С #130 F2 (PR #332) новый run GitHub закрепляет активный `review.system` "
        "(v4, с #350 — v5, с #498 — v7, с #318 — v8, с #498 Ч.4 — v10), "
        "если репозиторий не закрепил свой промпт"
    ) in plan
    assert "таблица А проверяет это на seed `[v4]`" in plan
    assert "с закреплённым `review.system:v4`, `v5`, `v7`, `v8` или `v10`" in plan
    assert (
        "После F2 seed v4 был активен для новых runs; после #350 новые runs закрепляют общий v5, "
        "после #498 — v7, после #318 — v8, после #498 Ч.4 — v10."
    ) in plan


def test_bitbucket_unsupported_settings_have_documented_422_shape_and_codes() -> None:
    spec, _ = read_from_filename(str(ROOT / "contracts/openapi.yaml"))
    response = spec["paths"]["/api/repos/{repo_id}"]["patch"]["responses"]["422"]
    description = response["description"]
    examples = response["content"]["application/json"]["examples"]

    for field, code in (
        ("waitForCi", "bitbucket_wait_for_ci_unsupported"),
        ("reviewEvent", "bitbucket_review_event_unsupported"),
    ):
        assert code in description
        assert examples[field]["value"] == {
            "detail": [{"loc": ["body", field], "msg": code, "type": "value_error"}]
        }
    assert "bitbucket_wait_for_ci_unsupported" in (ROOT / "docs/SYSTEM_DESIGN.md").read_text()
    assert "bitbucket_review_event_unsupported" in (ROOT / "docs/SYSTEM_DESIGN.md").read_text()


def test_pipeline_trace_table_keeps_upstream_manifest_and_bitbucket_rows() -> None:
    pipeline = (ROOT / "docs/PIPELINE_SPEC.md").read_text()
    trace_table = pipeline.split("| `tool` | `request`", 1)[1].split("\n\n", 1)[0]

    assert all(line.startswith("|") for line in trace_table.splitlines()[1:])
    assert "`retrieved_excerpt`" in trace_table
    assert "| `context.rag` |" in trace_table
    assert (
        "| `context.manifest` — только snapshot-путь с закреплённым v4, v5, v7, v8 или v10"
        in trace_table
    )
    assert "| `bitbucket.publish_review`" in trace_table
    assert "на `main` — `{outcome: not_ready" not in trace_table


def test_bitbucket_error_catalog_names_all_runtime_codes_and_byte_budget() -> None:
    pipeline = (ROOT / "docs/PIPELINE_SPEC.md").read_text()
    catalog = pipeline.split("## 6. Каталог `error_code`", 1)[1].split("## 6.1", 1)[0]
    for code in KNOWN_ERROR_CODES:
        if code.startswith("bitbucket_"):
            assert f"| `{code}` |" in catalog
    assert "32 MiB" in catalog
    assert "необязательн" in catalog
    assert "байт" in catalog


def test_context_build_trace_documents_shared_reason_values() -> None:
    pipeline = (ROOT / "docs/PIPELINE_SPEC.md").read_text()
    trace_table = pipeline.split("| `tool` | `request`", 1)[1].split("\n\n", 1)[0]
    context_row = next(
        line for line in trace_table.splitlines() if line.startswith("| `context.build`")
    )
    assert "`tree_unavailable`" in context_row
    assert "`budget`" in context_row
    assert "GitHub, GitLab и Bitbucket" in context_row


def test_bitbucket_downgrade_example_uses_existing_revisions() -> None:
    cicd = (ROOT / "docs/CICD.md").read_text()
    example = cicd.split("Например, ручной downgrade", 1)[1].split("полный актуальный состав", 1)[0]
    listed = set(re.findall(r"\b2026\d{4}_00(?:4[4-9]|5[01])\b", example))
    actual = {
        path.stem[:13]
        for path in (ROOT / "alembic/versions").glob("*.py")
        if re.fullmatch(r"2026\d{4}_00(?:4[4-9]|5[01])", path.stem[:13])
    }
    assert listed == actual


def test_bitbucket_live_acceptance_preserves_operator_probes() -> None:
    plan = (
        (ROOT / "docs/test-plan/bitbucket-acceptance-333.md")
        .read_text()
        .split("## Bitbucket Cloud acceptance (#333)", 1)[1]
    )
    for expected in (
        "HTTP-date",
        "один бакет квот",
        "недоступного fork",
        "более новый Run того же head",
        "migration head",
        "public API origin",
    ):
        assert expected in plan
