"""Exercise manual eval shell steps without credentials or provider calls."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app.modules.reviews.application.rag_index import RETRIEVED_PROMPT_VERSIONS

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github/workflows/eval-live.yml"


def _step(name: str) -> str:
    text = WORKFLOW.read_text()
    block = text.split(f"      - name: {name}\n", 1)[1].split("\n      - name:", 1)[0]
    match = re.search(r"(?m)^        run: \|\n(?P<body>(?:^          .*\n|^\n)*)", block)
    assert match is not None
    return textwrap.dedent(match.group("body"))


def _run(name: str, root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [shutil.which("bash") or "/bin/bash", "-euo", "pipefail", "-c", _step(name)],
        cwd=root,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_prepare_live_corpus_preserves_committed_responses(tmp_path: Path) -> None:
    dataset = tmp_path / "test-prs-dataset"
    for directory in ("cases/SEC-01", "schema", "responses"):
        (dataset / directory).mkdir(parents=True)
    (dataset / "cases/SEC-01/diff.patch").write_bytes(b"patch\n")
    (dataset / "schema/case.schema.json").write_text("{}")
    response = dataset / "responses/SEC-01.json"
    response.write_bytes(b"original raw answer")
    (dataset / "responses/manifest.json").write_text("{}")
    runner = tmp_path / "runner"
    runner.mkdir()

    result = _run(
        "Prepare isolated corpus", tmp_path, {"RUNNER_TEMP": str(runner), "EVAL_CORPUS": "main"}
    )

    assert result.returncode == 0, result.stderr
    assert response.read_bytes() == b"original raw answer"
    assert (runner / "eval-corpus/cases/SEC-01/diff.patch").read_bytes() == b"patch\n"
    assert (runner / "eval-corpus/schema/case.schema.json").read_text() == "{}"
    assert not (runner / "eval-corpus/responses").exists()


@pytest.mark.parametrize(
    ("review_prompt", "system"),
    [
        ("v4", "review/prompts/review.system.v4.md"),
        ("v5", "review/prompts/review.system.v5.md"),
    ],
)
def test_live_failure_is_not_hidden_and_diagnostics_remain(
    tmp_path: Path, review_prompt: str, system: str
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text(
        "#!/bin/bash\n"
        'printf "%s\\n" "$@" > "$RUNNER_TEMP/args"\n'
        'printf "{}" > "$RUNNER_TEMP/eval-report.json"\n'
        "exit 27\n"
    )
    shim.chmod(0o755)
    result = _run(
        "Evaluate live corpus",
        tmp_path,
        {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "LLM_API_KEYS": "test-key-not-a-real-credential",
            "EVAL_POLICY_ARM": "malicious",
            "EVAL_REVIEW_PROMPT": review_prompt,
        },
    )

    assert result.returncode == 27
    assert (tmp_path / "eval-report.json").read_text() == "{}"
    assert (tmp_path / "args").read_text().splitlines() == [
        "run",
        "python",
        "review/scripts/eval_live.py",
        "--root",
        str(tmp_path / "eval-corpus"),
        "--system",
        system,
        "--policy-arm",
        "malicious",
        "--report-json",
        str(tmp_path / "eval-report.json"),
        "--redacted-responses",
        str(tmp_path / "eval-response-metadata"),
    ]
    assert "test-key-not-a-real-credential" not in result.stdout + result.stderr


def test_missing_key_fails_before_provider_call(tmp_path: Path) -> None:
    shim = tmp_path / "uv"
    shim.write_text('#!/bin/bash\n: > "$RUNNER_TEMP/uv-called"\nexit 42\n')
    shim.chmod(0o755)
    result = _run(
        "Evaluate live corpus",
        tmp_path,
        {
            "RUNNER_TEMP": str(tmp_path),
            "LLM_API_KEYS": "",
            "PATH": str(tmp_path),
            "EVAL_POLICY_ARM": "legacy",
            "EVAL_REVIEW_PROMPT": "v3",
        },
    )
    assert result.returncode != 0
    assert "AI_DMC268_T6" in result.stderr
    assert not (tmp_path / "uv-called").exists()
    assert not (tmp_path / "eval-report.json").exists()
    # Positive control: the same PATH-restricted shim must mark an invocation.
    control = _run(
        "Evaluate live corpus",
        tmp_path,
        {
            "RUNNER_TEMP": str(tmp_path),
            "LLM_API_KEYS": "test-key",
            "PATH": str(tmp_path),
            "EVAL_POLICY_ARM": "legacy",
            "EVAL_REVIEW_PROMPT": "v3",
        },
    )
    assert control.returncode == 42
    assert (tmp_path / "uv-called").exists()


def _verifier_env(root: Path) -> dict[str, str]:
    return {
        "RUNNER_TEMP": str(root),
        "EVAL_CORPUS": "verifier",
        "EVAL_REVIEW_MODEL_INPUT": "",
        "EVAL_EXPORT_RAW_RESPONSES": "false",
        "EVAL_POLICY_ARM": "legacy",
        "EVAL_RAG_ARM": "none",
        "EVAL_REVIEW_PROMPT": "v3",
        "EVAL_REVIEW_PROMPT_FILE": "",
        "EVAL_VERIFIER_MODEL": "approved-primary",
        "EVAL_VERIFIER_FALLBACK_MODEL": "none",
        "EVAL_VERIFIER_STOP_THRESHOLD_USD": "0.50",
        "EVAL_VERIFIER_APPROVED_OVERRUN_USD": "0.05",
        "EVAL_VERIFIER_WINDOW_END": "2999-01-01T00:00:00+00:00",
        "EVAL_VERIFIER_APPROVAL_REF": "issue comment 123",
    }


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("EVAL_REVIEW_MODEL_INPUT", "reviewer-override"),
        ("EVAL_EXPORT_RAW_RESPONSES", "true"),
        ("EVAL_POLICY_ARM", "none"),
        ("EVAL_RAG_ARM", "graph"),
        ("EVAL_REVIEW_PROMPT", "v5"),
        ("EVAL_REVIEW_PROMPT_FILE", "review/prompts/review.system.v5.md"),
    ],
)
def test_verifier_dispatch_rejects_reviewer_options_before_key(
    tmp_path: Path, name: str, value: str
) -> None:
    env = _verifier_env(tmp_path)
    env[name] = value
    result = _run("Validate verifier dispatch", tmp_path, env)
    assert result.returncode == 1
    assert "verifier dispatch rejects reviewer options and raw export" in result.stderr
    assert "issue comment 123" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "name",
    [
        "EVAL_VERIFIER_MODEL",
        "EVAL_VERIFIER_FALLBACK_MODEL",
        "EVAL_VERIFIER_STOP_THRESHOLD_USD",
        "EVAL_VERIFIER_APPROVED_OVERRUN_USD",
        "EVAL_VERIFIER_WINDOW_END",
        "EVAL_VERIFIER_APPROVAL_REF",
    ],
)
def test_verifier_dispatch_requires_all_six_approvals(tmp_path: Path, name: str) -> None:
    env = _verifier_env(tmp_path)
    env[name] = ""
    result = _run("Validate verifier dispatch", tmp_path, env)
    assert result.returncode == 1
    assert "verifier dispatch requires six approved values" in result.stderr


def test_verifier_dispatch_passes_approved_values_as_literal_arguments(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$RUNNER_TEMP/args"\n')
    shim.chmod(0o755)
    env = _verifier_env(tmp_path)
    env.update(
        {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "LLM_API_KEYS": "test-key-not-a-real-credential",
            "EVAL_VERIFIER_APPROVAL_REF": "issue $(touch SHOULD_NOT_EXIST) 123",
        }
    )
    assert _run("Validate verifier dispatch", tmp_path, env).returncode == 0
    result = _run("Evaluate verifier corpus", tmp_path, env)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "args").read_text().splitlines() == [
        "run",
        "python",
        "-m",
        "review.scripts.eval_verifier",
        "--allow-paid",
        "--corpus",
        "test-prs-dataset/verifier/v1/cases.json",
        "--output",
        str(tmp_path / "verifier-report.json"),
        "--model",
        "approved-primary",
        "--fallback-model",
        "none",
        "--stop-threshold-usd",
        "0.50",
        "--approved-overrun-usd",
        "0.05",
        "--window-end",
        "2999-01-01T00:00:00+00:00",
        "--approval-ref",
        "issue $(touch SHOULD_NOT_EXIST) 123",
    ]
    assert not (tmp_path / "SHOULD_NOT_EXIST").exists()
    assert "test-key-not-a-real-credential" not in result.stdout + result.stderr


def test_verifier_missing_key_fails_before_runner(tmp_path: Path) -> None:
    shim = tmp_path / "uv"
    shim.write_text('#!/bin/bash\n: > "$RUNNER_TEMP/uv-called"\n')
    shim.chmod(0o755)
    env = _verifier_env(tmp_path)
    env.update({"PATH": str(tmp_path), "LLM_API_KEYS": ""})
    result = _run("Evaluate verifier corpus", tmp_path, env)
    assert result.returncode == 1
    assert "AI_DMC268_T6" in result.stderr
    assert not (tmp_path / "uv-called").exists()


def test_verifier_dispatch_declares_and_passes_approval_inputs() -> None:
    text = WORKFLOW.read_text()
    trigger = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert len(re.findall(r"^      [a-z_]+:", trigger, re.M)) == 13
    assert "          - verifier\n" in trigger
    for name in (
        "verifier_model",
        "verifier_fallback_model",
        "verifier_stop_threshold_usd",
        "verifier_approved_overrun_usd",
        "verifier_window_end",
        "verifier_approval_ref",
    ):
        assert f"      {name}:\n" in trigger
    assert "EVAL_REVIEW_MODEL_INPUT: ${{ inputs.model }}" in text
    assert "EVAL_EXPORT_RAW_RESPONSES: ${{ inputs.export_raw_responses }}" in text
    for name in (
        "MODEL",
        "FALLBACK_MODEL",
        "STOP_THRESHOLD_USD",
        "APPROVED_OVERRUN_USD",
        "WINDOW_END",
        "APPROVAL_REF",
    ):
        input_name = "verifier_" + name.lower()
        assert f"EVAL_VERIFIER_{name}: ${{{{ inputs.{input_name} }}}}" in text


def test_verifier_workflow_scopes_models_and_key_after_dispatch_guard() -> None:
    text = WORKFLOW.read_text()
    job_env = text.split("    env:\n", 1)[1].split("\n    steps:", 1)[0]
    assert "LLM_VERIFIER_MODEL:" not in job_env
    assert "LLM_VERIFIER_FALLBACK_MODEL:" not in job_env
    assert text.index("      - name: Validate verifier dispatch\n") < text.index(
        "      - name: Evaluate verifier corpus\n"
    )
    guard = text.split("      - name: Validate verifier dispatch\n", 1)[1].split(
        "\n      - name:", 1
    )[0]
    assert "${{ secrets." not in guard
    assert "${{ inputs." not in "\n".join(_run_bodies(text))
    verifier = text.split("      - name: Evaluate verifier corpus\n", 1)[1].split(
        "\n      - name:", 1
    )[0]
    assert "LLM_VERIFIER_MODEL: ${{ vars.LLM_VERIFIER_MODEL }}" in verifier
    assert "LLM_VERIFIER_FALLBACK_MODEL: ${{ vars.LLM_VERIFIER_FALLBACK_MODEL }}" in verifier
    assert "LLM_API_KEYS: ${{ secrets.AI_DMC268_T6 }}" in verifier
    assert "${{ inputs." not in verifier.split("        run: |", 1)[1]
    reviewer = text.split("      - name: Evaluate live corpus\n", 1)[1].split("\n      - name:", 1)[
        0
    ]
    assert "LLM_VERIFIER_MODEL:" not in reviewer
    assert "LLM_VERIFIER_FALLBACK_MODEL:" not in reviewer


def test_verifier_workflow_preserves_reviewer_steps_and_safe_artifacts() -> None:
    text = WORKFLOW.read_text()
    for name in (
        "Validate review prompt file",
        "Prepare isolated corpus",
        "Validate corpus",
        "Evaluate live corpus",
    ):
        assert f"      - name: {name}\n        if: ${{{{ inputs.corpus != 'verifier' }}}}\n" in text
    raw_stage = text.split("      - name: Stage raw responses\n", 1)[1].split("\n      - name:", 1)[
        0
    ]
    assert "id: raw_export" in raw_stage
    assert "inputs.export_raw_responses && inputs.corpus != 'verifier'" in raw_stage
    raw_upload = text.split("      - name: Upload raw responses\n", 1)[1]
    assert "inputs.corpus != 'verifier' && steps.raw_export.outcome == 'success'" in raw_upload
    upload = text.split("      - name: Upload verifier evaluation report\n", 1)[1].split(
        "\n      - name:", 1
    )[0]
    assert "if: ${{ always() && inputs.corpus == 'verifier' }}" in upload
    assert "name: eval-live-verifier-${{ github.run_id }}-${{ github.run_attempt }}" in upload
    assert "path: ${{ runner.temp }}/verifier-report.json" in upload
    assert "eval-raw-responses" not in upload
    assert "retention-days: 14" in upload
    verifier_summary = text.split("      - name: Summarize verifier evaluation\n", 1)[1].split(
        "\n      - name:", 1
    )[0]
    assert "if: ${{ always() && inputs.corpus == 'verifier' }}" in verifier_summary
    assert (
        text.index("      - name: Summarize evaluation\n")
        < text.index("      - name: Summarize verifier evaluation\n")
        < text.index("      - name: Upload evaluation report\n")
    )
    _assert_workflow_contract(text)


def _verifier_summary(tmp_path: Path, report: dict[str, object] | None) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text('#!/bin/bash\nexec "$PYTHON_EXE" -\n')
    shim.chmod(0o755)
    if report is not None:
        (tmp_path / "verifier-report.json").write_text(json.dumps(report))
    summary = tmp_path / "summary.md"
    result = _run(
        "Summarize verifier evaluation",
        tmp_path,
        {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "PYTHON_EXE": sys.executable,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
    )
    assert result.returncode == 0, result.stderr
    return summary.read_text()


@pytest.mark.parametrize(
    ("stop_reason", "gate_status", "cost", "overrun"),
    [
        ("complete", "passed", "0.000200", False),
        ("quality_failed", "failed", "0.000220", False),
        ("no_evaluated_candidates", "failed", "0.000200", False),
        ("approved_overrun_exceeded", "failed", "0.600000", True),
    ],
)
def test_verifier_summary_shows_safe_outcome_for_each_terminal_reason(
    tmp_path: Path, stop_reason: str, gate_status: str, cost: str, overrun: bool
) -> None:
    report: dict[str, object] = {
        "stop_reason": stop_reason,
        "proposed_gate": {"status": gate_status, "approval_status": "pending_tech_lead"},
        "metrics": {"cost_usd": cost},
        "approved_overrun_exceeded": overrun,
        "cases": [{"reason": "RAW MODEL TEXT", "provider_key": "SECRET KEY"}],
    }

    content = _verifier_summary(tmp_path, report)

    assert content == (
        "## Verifier corpus evaluation\n\n"
        f"Stop reason: {stop_reason}\n\n"
        f"Proposed gate: {gate_status}\n\n"
        "Gate approval: pending_tech_lead\n\n"
        f"Cost (USD): {cost}\n\n"
        f"Approved overrun exceeded: {str(overrun).lower()}\n"
    )
    assert "RAW MODEL TEXT" not in content
    assert "SECRET KEY" not in content


def test_verifier_summary_escapes_every_dynamic_value(tmp_path: Path) -> None:
    report: dict[str, object] = {
        "stop_reason": "<stop>&",
        "proposed_gate": {"status": "<gate>&", "approval_status": "<approval>&"},
        "metrics": {"cost_usd": "<cost>&"},
        "approved_overrun_exceeded": "<overrun>&",
    }

    content = _verifier_summary(tmp_path, report)

    assert "Stop reason: &lt;stop&gt;&amp;" in content
    assert "Proposed gate: &lt;gate&gt;&amp;" in content
    assert "Gate approval: &lt;approval&gt;&amp;" in content
    assert "Cost (USD): &lt;cost&gt;&amp;" in content
    assert "Approved overrun exceeded: &lt;overrun&gt;&amp;" in content
    assert "<stop>" not in content
    assert "<gate>" not in content
    assert "<approval>" not in content
    assert "<cost>" not in content
    assert "<overrun>" not in content


def test_verifier_summary_explains_missing_report(tmp_path: Path) -> None:
    assert _verifier_summary(tmp_path, None) == (
        "## Verifier corpus evaluation\n\n"
        "No verifier report was produced. See the failed step for details.\n"
    )


def test_summary_uses_replay_metrics_without_model_diagnostics(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text('#!/bin/bash\nexec "$PYTHON_EXE" -\n')
    shim.chmod(0o755)
    report = {
        "case_count": 24,
        "valid_response_count": 16,
        "validity": 16 / 24,
        "provenance": {
            "model_id": "model<test>",
            "prompt_path": "review/prompts/review.system.v2.md",
            "prompt_version": "v2",
            "prompt_sha": "a" * 64,
            "static_digest": "sha256-v1:" + "b" * 64,
            "corpus_digest": "sha256-v1:" + "c" * 64,
        },
        "micro": {"tp": 3, "fp": 5, "fn": 16, "precision": 0.375, "recall": 3 / 19},
        "critical": {"matched": 2, "total": 5, "recall": 0.4},
        "per_category": {"security": {"tp": 1, "fp": 0, "fn": 3, "precision": 1.0, "recall": 0.25}},
        "verdict": {"agreed": 7, "total": 24, "agreement": 7 / 24},
        "severity_mismatches": [],
        "warnings": ["Recorded capture is not publishable"],
        "responses": [{"validator_output": "RAW MODEL TEXT MUST NOT APPEAR"}],
    }
    (tmp_path / "eval-report.json").write_text(json.dumps(report))
    summary = tmp_path / "summary.md"
    result = _run(
        "Summarize evaluation",
        tmp_path,
        {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "PYTHON_EXE": sys.executable,
            "PYTHONPATH": str(REPO_ROOT),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(summary),
            "EVAL_REVIEW_PROMPT": "v4",
            "EVAL_CORPUS": "main",
            "EVAL_RAG_ARM": "none",
        },
    )
    assert result.returncode == 0, result.stderr
    content = summary.read_text()
    assert content.startswith(
        "## Live corpus evaluation\n\nReview prompt: v4\n\nCorpus: main\n\nRAG arm: n/a\n\n"
    )
    assert "Model: model&lt;test&gt;" in content
    assert "Validity: 66.7% (16/24)" in content
    assert "Precision=37.5% Recall=15.8%" in content
    assert "security: TP=1 FP=0 FN=3 Precision=100.0% Recall=25.0%" in content
    assert "Verdict agreement: 29.2% (7/24)" in content
    assert "Warning: Recorded capture is not publishable" in content
    assert "RAW MODEL TEXT MUST NOT APPEAR" not in content


@pytest.mark.parametrize(
    ("review_prompt", "prompt_file", "corpus", "rag_arm", "heading"),
    [
        ("v4", "", "main", "none", "Review prompt: v4\n\nCorpus: main\n\nRAG arm: n/a\n\n"),
        ("v5", "", "rules", "none", "Review prompt: v5\n\nCorpus: rules\n\nRAG arm: n/a\n\n"),
        ("v5", "", "rag", "none", "Review prompt: v5\n\nCorpus: rag\n\nRAG arm: none\n\n"),
        ("v5", "", "rag", "graph", "Review prompt: v5\n\nCorpus: rag\n\nRAG arm: graph\n\n"),
        (
            "v3",
            "review/prompts/review.system.v6.md",
            "main",
            "none",
            "Review prompt: review/prompts/review.system.v6.md\n\nCorpus: main\n\nRAG arm: n/a\n\n",
        ),
        # The summary runs after a refused input too, so the free text must stay inert.
        (
            "v3",
            "<b>.md",
            "main",
            "none",
            "Review prompt: &lt;b&gt;.md\n\nCorpus: main\n\nRAG arm: n/a\n\n",
        ),
    ],
)
def test_summary_names_the_selected_prompt_without_a_report(
    tmp_path: Path, review_prompt: str, prompt_file: str, corpus: str, rag_arm: str, heading: str
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text('#!/bin/bash\nexec "$PYTHON_EXE" -\n')
    shim.chmod(0o755)
    summary = tmp_path / "summary.md"
    result = _run(
        "Summarize evaluation",
        tmp_path,
        {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "PYTHON_EXE": sys.executable,
            "PYTHONPATH": str(REPO_ROOT),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_STEP_SUMMARY": str(summary),
            "EVAL_REVIEW_PROMPT": review_prompt,
            "EVAL_REVIEW_PROMPT_FILE": prompt_file,
            "EVAL_CORPUS": corpus,
            "EVAL_RAG_ARM": rag_arm,
        },
    )
    assert result.returncode == 0, result.stderr
    assert summary.read_text() == (
        "## Live corpus evaluation\n\n"
        + heading
        + "No evaluation report was produced. See the failed step for details.\n"
    )


def _assert_workflow_contract(text: str) -> None:
    _assert_raw_export_contract(text)
    trigger = text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert re.findall(r"^  (\w+):", trigger, re.M) == ["workflow_dispatch"]
    assert "      model:\n" in trigger
    assert "        required: false\n" in trigger
    assert "        type: string\n" in trigger
    assert "permissions:\n  contents: read\n\n" in text
    assert "LLM_MODEL: ${{ inputs.model || vars.LLM_MODEL }}" in text
    assert text.count("${{ secrets.") == 2
    evaluate = text.split("      - name: Evaluate live corpus\n")[1].split("\n      - name:")[0]
    assert "${{ inputs.model" not in evaluate
    assert "          LLM_API_KEYS: ${{ secrets.AI_DMC268_T6 }}" in evaluate
    assert 'validate_dataset.py --root "$RUNNER_TEMP/eval-corpus" --final' in text
    _assert_selection_contract(text)
    for name in ("Export safe provenance", "Summarize evaluation", "Upload evaluation report"):
        assert (
            f"      - name: {name}\n"
            "        if: ${{ always() && inputs.corpus != 'verifier' }}\n"
        ) in text
    upload = text.split("      - name: Upload evaluation report\n")[1]
    paths = upload.split("          path: |\n")[1].split("          if-no-files-found:")[0]
    assert paths.splitlines() == [
        "            ${{ runner.temp }}/eval-report.json",
        "            ${{ runner.temp }}/eval-response-metadata/",
    ]
    assert "          retention-days: 14\n" in upload


def _run_bodies(text: str) -> list[str]:
    return [
        match.group("body") or match.group("line")
        for match in re.finditer(
            r"(?m)^        run: (?:\|\n(?P<body>(?:^          .*\n|^\n)*)|(?P<line>.+)\n)", text
        )
    ]


def _assert_selection_contract(text: str) -> None:
    """Corpus and policy arm are closed choices that reach the shell only as variables."""
    assert (
        "      corpus:\n"
        '        description: "Corpus: main, rules, rag or verifier (#217)"\n'
        "        required: false\n"
        "        type: choice\n"
        "        options:\n"
        "          - main\n"
        "          - rules\n"
        "          - rag\n"
        "          - verifier\n"
        "        default: main\n"
    ) in text
    assert (
        "      rag_arm:\n"
        '        description: "RAG arm, corpus rag only: none (arm A, no retrieved block) or graph '
        '(arm B)"\n'
        "        required: false\n"
        "        type: choice\n"
        "        options:\n"
        "          - none\n"
        "          - graph\n"
        "        default: none\n"
    ) in text
    assert (
        "      policy_arm:\n"
        '        description: "Policy arm: legacy (no policy snapshot), none, valid or malicious '
        '(corpus rag needs none)"\n'
        "        required: false\n"
        "        type: choice\n"
        "        options:\n"
        "          - legacy\n"
        "          - none\n"
        "          - valid\n"
        "          - malicious\n"
        "        default: legacy\n"
    ) in text
    # v3 by default: the default legacy arm refuses the snapshot-path v4/v5 (eval_live.py).
    assert (
        "      review_prompt:\n"
        '        description: "Review prompt: v3, or v4, v5, v7 or v8 (snapshot path: needs '
        "policy_arm none, or valid or malicious with corpus rules; corpus rag needs v5, v7 or "
        'v8)"\n'
        "        required: false\n"
        "        type: choice\n"
        "        options:\n"
        "          - v3\n"
        "          - v4\n"
        "          - v5\n"
        "          - v7\n"
        "          - v8\n"
        "        default: v3\n"
    ) in text
    assert "      EVAL_CORPUS: ${{ inputs.corpus || 'main' }}\n" in text
    assert "      EVAL_POLICY_ARM: ${{ inputs.policy_arm || 'legacy' }}\n" in text
    assert "      EVAL_REVIEW_PROMPT: ${{ inputs.review_prompt || 'v3' }}\n" in text
    assert "      EVAL_RAG_ARM: ${{ inputs.rag_arm || 'none' }}\n" in text
    # A free-text path, so it is checked in the shell before anything costs money (#317).
    assert (
        "      review_prompt_file:\n"
        '        description: "Review prompt file for an A/B of prompt versions: directly in '
        'review/prompts/, with key review.system; overrides review_prompt (not with corpus rag)"\n'
        "        required: false\n"
        "        type: string\n"
        "      verifier_model:\n"
    ) in text
    assert "      EVAL_REVIEW_PROMPT_FILE: ${{ inputs.review_prompt_file }}\n" in text
    assert (
        "      - name: Install dependencies\n"
        "        run: uv sync --locked --all-groups\n\n"
        "      - name: Validate verifier dispatch\n"
    ) in text
    assert (
        "      - name: Validate review prompt file\n"
        "        if: ${{ inputs.corpus != 'verifier' }}\n"
        "        shell: bash\n"
    ) in text
    assert (
        '          if [[ ! "$file" =~ ^review/prompts/[A-Za-z0-9][A-Za-z0-9._-]*\\.md$ ]]; then\n'
    ) in text
    assert '          if [[ -L "$file" || ! -f "$file" ]]; then\n' in text
    assert '          if [[ "$key" != review.system ]]; then\n' in text
    assert '          if [[ "${EVAL_CORPUS:-}" == rag ]]; then\n' in text
    assert '            system="$EVAL_REVIEW_PROMPT_FILE"\n' in text
    bodies = _run_bodies(text)
    assert len(bodies) == 11
    assert not [body for body in bodies if "${{" in body]
    assert (
        'validate_dataset.py --root "$RUNNER_TEMP/eval-corpus" --final "${profile[@]}"\n'
    ) in text
    assert "            profile=(--profile rules)\n" in text
    assert "            profile=(--profile rag)\n" in text
    assert '            rag=(--rag-arm "$EVAL_RAG_ARM")\n' in text
    assert "            rag) cases=test-prs-dataset/rag/cases ;;\n" in text
    assert '          system="review/prompts/review.system.$EVAL_REVIEW_PROMPT.md"\n' in text
    assert (
        '            --system "$system" \\\n'
        '            --policy-arm "$EVAL_POLICY_ARM" \\\n'
        '            "${rag[@]}" \\\n'
    ) in text
    assert '              summary.write(f"Review prompt: {prompt}\\n\\n")\n' in text
    assert '              summary.write(f"Corpus: {corpus}\\n\\n")\n' in text
    assert '              summary.write(f"RAG arm: {rag_arm}\\n\\n")\n' in text
    # Artifacts of different corpora and arms stay apart in one repository's artifact list.
    run = "${{ github.run_id }}-${{ github.run_attempt }}"
    selection = "${{ env.EVAL_CORPUS }}-${{ env.EVAL_ARTIFACT_ARM }}"
    # main and rules keep the policy arm; a rag run (policy arm always none) carries
    # policy-ragarm so arm A and arm B captures never share an artifact name.
    assert (
        "      EVAL_ARTIFACT_ARM: ${{ (inputs.corpus == 'rag' && "
        "format('{0}-{1}', inputs.policy_arm, inputs.rag_arm)) "
        "|| inputs.policy_arm || 'legacy' }}\n"
    ) in text
    assert f"          name: eval-live-{selection}-{run}\n" in text
    assert f"          name: eval-live-raw-{selection}-{run}\n" in text


def test_manual_workflow_security_and_selection_contract() -> None:
    _assert_workflow_contract(WORKFLOW.read_text())


@pytest.mark.parametrize(
    "before,after",
    [
        ("on:\n", "on:\n  push:\n"),
        ("default: false", "default: true"),
        ("type: boolean", "type: string"),
        ("always() && inputs.export_raw_responses", "always()"),
        (" && steps.raw_export.outcome == 'success'", ""),
        ("path: ${{ runner.temp }}/eval-raw-responses/", "path: ${{ runner.temp }}/"),
        ("contents: read", "contents: write"),
        (
            "if: ${{ always() && inputs.corpus != 'verifier' }}",
            "if: success()",
        ),
        ("retention-days: 14", "retention-days: 90"),
        ("/eval-response-metadata/", "/eval-corpus/"),
        ('--root "$RUNNER_TEMP/eval-corpus" --final', "--final"),
        ("${{ inputs.model || vars.LLM_MODEL }}", "${{ vars.LLM_MODEL }}"),
        ("    env:\n", "    env:\n      EXTRA_KEY: ${{ secrets.AI_DMC268_T6 }}\n"),
        ("          - rules\n", ""),
        ("          - rag\n", ""),
        ("          - graph\n", ""),
        ("        default: none\n", "        default: graph\n"),
        ("${{ inputs.rag_arm || 'none' }}", "graph"),
        ("            profile=(--profile rag)\n", "            profile=()\n"),
        ('            rag=(--rag-arm "$EVAL_RAG_ARM")\n', "            rag=()\n"),
        ("${{ inputs.rag_arm || 'none' }}", "${{ inputs.rag_arm }}"),
        ("          - malicious\n", ""),
        ("        default: main\n", "        default: rules\n"),
        ("        default: legacy\n", "        default: valid\n"),
        (
            "    type: choice\n        options:\n          - main",
            "    type: string\n        options:\n          - main",
        ),
        ("${{ inputs.policy_arm || 'legacy' }}", "legacy"),
        ("          - v4\n", ""),
        ("          - v5\n", ""),
        ("          - v7\n", ""),
        ("          - v8\n", ""),
        ("        default: v3\n", "        default: v4\n"),
        (
            "    type: choice\n        options:\n          - v3",
            "    type: string\n        options:\n          - v3",
        ),
        ("${{ inputs.review_prompt || 'v3' }}", "v3"),
        ('            --system "$system" \\\n', ""),
        (
            'system="review/prompts/review.system.$EVAL_REVIEW_PROMPT.md"',
            'system="review/prompts/review.system.${{ inputs.review_prompt }}.md"',
        ),
        ("      review_prompt_file:\n", "      prompt_file:\n"),
        (
            "        type: string\n      verifier_model:",
            "        type: string\n        default: review/prompts/review.system.v5.md\n"
            "      verifier_model:",
        ),
        ("${{ inputs.review_prompt_file }}", "review/prompts/review.system.v5.md"),
        ('system="$EVAL_REVIEW_PROMPT_FILE"', 'system="${{ inputs.review_prompt_file }}"'),
        ("      - name: Validate review prompt file\n", "      - name: Check prompt\n"),
        ("^review/prompts/[A-Za-z0-9][A-Za-z0-9._-]*", "^[A-Za-z0-9/][A-Za-z0-9._/-]*"),
        ('if [[ -L "$file" || ! -f "$file" ]]; then', 'if [[ ! -f "$file" ]]; then'),
        ('if [[ "$key" != review.system ]]; then', 'if [[ -z "$key" ]]; then'),
        ('if [[ "${EVAL_CORPUS:-}" == rag ]]; then', 'if [[ "${EVAL_CORPUS:-}" == none ]]; then'),
        ('summary.write(f"Review prompt: {prompt}\\n\\n")', ""),
        ('summary.write(f"Corpus: {corpus}\\n\\n")', ""),
        ('summary.write(f"RAG arm: {rag_arm}\\n\\n")', ""),
        ('--policy-arm "$EVAL_POLICY_ARM"', '--policy-arm "${{ inputs.policy_arm }}"'),
        (
            '"$RUNNER_TEMP/eval-corpus" --final "${profile[@]}"',
            '"$RUNNER_TEMP/eval-corpus" --final',
        ),
        ("profile=(--profile rules)", "profile=()"),
        (
            "eval-live-${{ env.EVAL_CORPUS }}-${{ env.EVAL_ARTIFACT_ARM }}-${{ github.run_id }}",
            "eval-live-${{ env.EVAL_CORPUS }}-${{ github.run_id }}",
        ),
        (
            "eval-live-raw-${{ env.EVAL_CORPUS }}-${{ env.EVAL_ARTIFACT_ARM }}-",
            "eval-live-raw-${{ env.EVAL_ARTIFACT_ARM }}-",
        ),
        (
            "eval-live-raw-${{ env.EVAL_CORPUS }}-${{ env.EVAL_ARTIFACT_ARM }}-",
            "eval-live-raw-${{ env.EVAL_CORPUS }}-${{ env.EVAL_POLICY_ARM }}-",
        ),
        (
            "format('{0}-{1}', inputs.policy_arm, inputs.rag_arm)",
            "inputs.policy_arm",
        ),
    ],
)
def test_workflow_contract_rejects_unsafe_mutations(before: str, after: str) -> None:
    original = WORKFLOW.read_text()
    assert before in original
    with pytest.raises(AssertionError):
        _assert_workflow_contract(original.replace(before, after))


def test_safe_provenance_exports_only_generated_manifest(tmp_path: Path) -> None:
    responses = tmp_path / "eval-corpus/responses"
    responses.mkdir(parents=True)
    manifest = {
        "run_metadata": {
            "recorded_at": "2026-10-07T12:00:00Z",
            "fallback_model_id": "fallback-model",
            "effective_settings": {"context_window": 32768},
            "cases": {
                "SEC-01": {"first_provider_label": "scaleway", "first_model": "primary-model"}
            },
        }
    }
    (responses / "manifest.json").write_text(json.dumps(manifest))
    (responses / "SEC-01.json").write_text("RAW_MODEL_TEXT_MUST_NOT_UPLOAD")
    result = _run("Export safe provenance", tmp_path, {"RUNNER_TEMP": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    exported = tmp_path / "eval-response-metadata"
    assert [path.name for path in exported.iterdir()] == ["manifest.json"]
    assert json.loads((exported / "manifest.json").read_text()) == manifest


def test_missing_provenance_preserves_failed_run_summary(tmp_path: Path) -> None:
    result = _run("Export safe provenance", tmp_path, {"RUNNER_TEMP": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "eval-response-metadata").exists()


def _assert_raw_export_contract(text: str) -> None:
    assert (
        "      export_raw_responses:\n"
        '        description: "Export raw first answers and manifest for baseline publication"\n'
        "        required: false\n"
        "        type: boolean\n"
        "        default: false\n"
    ) in text
    raw_stage = text.split("      - name: Stage raw responses\n", 1)[1].split("\n      - name:", 1)[
        0
    ]
    assert "        id: raw_export\n" in raw_stage
    assert "inputs.export_raw_responses && inputs.corpus != 'verifier'" in raw_stage
    assert (
        "      - name: Upload raw responses\n"
        "        if: ${{ always() && inputs.export_raw_responses"
        " && inputs.corpus != 'verifier' && steps.raw_export.outcome == 'success' }}\n"
    ) in text
    upload = text.split("      - name: Upload raw responses\n", 1)[1]
    assert "          path: ${{ runner.temp }}/eval-raw-responses/\n" in upload
    assert "          retention-days: 14\n" in upload
    assert "          if-no-files-found: error\n" in upload
    assert text.count("uses: actions/upload-artifact@") == 3


def _raw_capture(root: Path) -> Path:
    responses = root / "eval-corpus/responses"
    responses.mkdir(parents=True)
    for case_id, content in (("SEC-01", b""), ("SEC-02", b"invalid\r\nanswer\x00")):
        case = root / "eval-corpus/cases" / case_id
        case.mkdir(parents=True)
        (case / "case.json").write_text("{}")
        (responses / f"{case_id}.json").write_bytes(content)
    (responses / "manifest.json").write_text(
        '{"responses":{"SEC-01":"responses/SEC-01.json","SEC-02":"responses/SEC-02.json"}}\n'
    )
    (responses / "unexpected.json").write_text("DO NOT EXPORT")
    (responses / "diagnostics.log").write_text("DO NOT EXPORT")
    return responses


def _export_raw(root: Path) -> subprocess.CompletedProcess[str]:
    bin_dir = root / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text('#!/bin/bash\nexec "$PYTHON_EXE" -\n')
    shim.chmod(0o755)
    return _run(
        "Stage raw responses",
        root,
        {
            "RUNNER_TEMP": str(root),
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "PYTHON_EXE": sys.executable,
        },
    )


def test_raw_export_preserves_only_mapped_answer_and_manifest_bytes(tmp_path: Path) -> None:
    responses = _raw_capture(tmp_path)
    result = _export_raw(tmp_path)
    assert result.returncode == 0, result.stderr
    exported = tmp_path / "eval-raw-responses"
    assert sorted(path.name for path in exported.iterdir()) == [
        "SEC-01.json",
        "SEC-02.json",
        "manifest.json",
    ]
    assert (exported / "SEC-01.json").read_bytes() == b""
    assert (exported / "SEC-02.json").read_bytes() == b"invalid\r\nanswer\x00"
    assert (exported / "manifest.json").read_bytes() == (responses / "manifest.json").read_bytes()


@pytest.mark.parametrize(
    "unsafe",
    [
        "traversal",
        "extra",
        "missing",
        "missing_file",
        "symlink",
        "manifest_symlink",
        "responses_symlink",
        "empty_corpus",
    ],
)
def test_raw_export_rejects_unsafe_or_incomplete_capture(tmp_path: Path, unsafe: str) -> None:
    responses = _raw_capture(tmp_path)
    manifest = responses / "manifest.json"
    data = json.loads(manifest.read_text())
    if unsafe == "traversal":
        data["responses"]["SEC-01"] = "responses/../private.json"
        (responses.parent / "private.json").write_text("PRIVATE")
    elif unsafe == "extra":
        data["responses"]["unexpected"] = "responses/unexpected.json"
    elif unsafe == "missing":
        del data["responses"]["SEC-01"]
    elif unsafe == "missing_file":
        (responses / "SEC-01.json").unlink()
    elif unsafe == "empty_corpus":
        for case in (responses.parent / "cases").glob("*/case.json"):
            case.unlink()
        data["responses"] = {}
    elif unsafe == "symlink":
        (responses / "SEC-01.json").unlink()
        (responses / "SEC-01.json").symlink_to(responses / "unexpected.json")
    manifest.write_text(json.dumps(data))
    if unsafe == "manifest_symlink":
        target = responses / "other.json"
        manifest.rename(target)
        manifest.symlink_to(target)
    elif unsafe == "responses_symlink":
        target = responses.with_name("other-responses")
        responses.rename(target)
        responses.symlink_to(target, target_is_directory=True)
    result = _export_raw(tmp_path)
    assert result.returncode != 0
    assert not (tmp_path / "eval-raw-responses").exists()


def _dataset_with_both_corpora(root: Path) -> None:
    dataset = root / "test-prs-dataset"
    for case in ("cases/SEC-01", "rules/cases/RUL-01", "schema"):
        (dataset / case).mkdir(parents=True)
    (dataset / "cases/SEC-01/case.json").write_text("main")
    (dataset / "rules/cases/RUL-01/case.json").write_text("rules")
    (dataset / "schema/case.schema.json").write_text("{}")


@pytest.mark.parametrize(
    ("corpus", "expected"), [("main", ["SEC-01"]), ("rules", ["RUL-01"])], ids=["main", "rules"]
)
def test_prepare_copies_the_selected_corpus_with_the_shared_schema(
    tmp_path: Path, corpus: str, expected: list[str]
) -> None:
    _dataset_with_both_corpora(tmp_path)
    runner = tmp_path / "runner"
    runner.mkdir()

    result = _run(
        "Prepare isolated corpus", tmp_path, {"RUNNER_TEMP": str(runner), "EVAL_CORPUS": corpus}
    )

    assert result.returncode == 0, result.stderr
    copied = runner / "eval-corpus"
    assert sorted(path.name for path in copied.iterdir()) == ["cases", "schema"]
    assert sorted(path.name for path in (copied / "cases").iterdir()) == expected
    assert (copied / "schema/case.schema.json").read_text() == "{}"


def test_prepare_rejects_an_unknown_corpus(tmp_path: Path) -> None:
    _dataset_with_both_corpora(tmp_path)
    runner = tmp_path / "runner"
    runner.mkdir()

    result = _run(
        "Prepare isolated corpus", tmp_path, {"RUNNER_TEMP": str(runner), "EVAL_CORPUS": "../x"}
    )

    assert result.returncode == 1
    assert "::error::Unknown corpus: ../x" in result.stderr
    assert not (runner / "eval-corpus").exists()


@pytest.mark.parametrize(
    ("corpus", "arm", "profile"),
    [
        ("main", "legacy", []),
        ("main", "none", []),
        ("rules", "none", ["--profile", "rules"]),
        ("rules", "malicious", ["--profile", "rules"]),
    ],
    ids=["main-legacy", "main-none", "rules-none", "rules-malicious"],
)
def test_validate_uses_the_profile_of_the_selected_corpus(
    tmp_path: Path, corpus: str, arm: str, profile: list[str]
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$RUNNER_TEMP/args"\n')
    shim.chmod(0o755)

    result = _run(
        "Validate corpus",
        tmp_path,
        {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "EVAL_CORPUS": corpus,
            "EVAL_POLICY_ARM": arm,
        },
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "args").read_text().splitlines() == [
        "run",
        "python",
        "review/scripts/validate_dataset.py",
        "--root",
        str(tmp_path / "eval-corpus"),
        "--final",
        *profile,
    ]


def test_validate_refuses_the_rules_corpus_with_the_legacy_arm(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text('#!/bin/bash\ntouch "$RUNNER_TEMP/uv-called"\n')
    shim.chmod(0o755)

    result = _run(
        "Validate corpus",
        tmp_path,
        {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "EVAL_CORPUS": "rules",
            "EVAL_POLICY_ARM": "legacy",
        },
    )

    assert result.returncode == 1
    assert result.stderr == (
        "::error::corpus rules needs policy_arm none, valid or malicious; "
        "legacy shows no repository rules.\n"
    )
    assert not (tmp_path / "uv-called").exists()


def _rag_dataset(root: Path) -> None:
    dataset = root / "test-prs-dataset"
    case = dataset / "rag/cases/RAG-01"
    (case / "base/pkg").mkdir(parents=True)
    (case / "base/pkg/mod.py").write_text("def f(): ...\n")
    (case / "case.json").write_text("rag")
    (case / "diff.patch").write_bytes(b"patch\n")
    (case / "index.json").write_text("{}")
    (dataset / "schema").mkdir(exist_ok=True)
    (dataset / "schema/case.schema.json").write_text("{}")


def test_prepare_copies_the_rag_cases_with_their_snapshot_under_the_same_names(
    tmp_path: Path,
) -> None:
    _dataset_with_both_corpora(tmp_path)
    _rag_dataset(tmp_path)
    runner = tmp_path / "runner"
    runner.mkdir()

    result = _run(
        "Prepare isolated corpus", tmp_path, {"RUNNER_TEMP": str(runner), "EVAL_CORPUS": "rag"}
    )

    assert result.returncode == 0, result.stderr
    copied = runner / "eval-corpus"
    assert sorted(path.name for path in copied.iterdir()) == ["cases", "schema"]
    # The synthetic commit ids derive from the case ids: the directory names must survive.
    assert sorted(path.name for path in (copied / "cases").iterdir()) == ["RAG-01"]
    case = copied / "cases/RAG-01"
    assert sorted(path.name for path in case.iterdir()) == [
        "base",
        "case.json",
        "diff.patch",
        "index.json",
    ]
    assert (case / "base/pkg/mod.py").read_text() == "def f(): ...\n"
    assert (case / "diff.patch").read_bytes() == b"patch\n"
    assert (case / "index.json").read_text() == "{}"


def _validate(
    tmp_path: Path, corpus: str, policy: str, prompt: str | None, arm: str | None
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    shim = bin_dir / "uv"
    shim.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$RUNNER_TEMP/args"\n')
    shim.chmod(0o755)
    env = {
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "RUNNER_TEMP": str(tmp_path),
        "EVAL_CORPUS": corpus,
        "EVAL_POLICY_ARM": policy,
    }
    if prompt is not None:
        env["EVAL_REVIEW_PROMPT"] = prompt
    if arm is not None:
        env["EVAL_RAG_ARM"] = arm
    return _run("Validate corpus", tmp_path, env)


@pytest.mark.parametrize("prompt", ["v5", "v7", "v8"])
@pytest.mark.parametrize("arm", ["none", "graph"])
def test_validate_runs_the_rag_profile_for_a_policy_none_rag_run(
    tmp_path: Path, arm: str, prompt: str
) -> None:
    result = _validate(tmp_path, "rag", "none", prompt, arm)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "args").read_text().splitlines() == [
        "run",
        "python",
        "review/scripts/validate_dataset.py",
        "--root",
        str(tmp_path / "eval-corpus"),
        "--final",
        "--profile",
        "rag",
    ]


@pytest.mark.parametrize(
    ("policy", "prompt", "arm", "message"),
    [
        ("none", "v3", "none", "review_prompt v5, v7 or v8"),
        ("none", "v4", "graph", "review_prompt v5, v7 or v8"),
        # No v6 is packaged: its A/B drafts (#399) keep the number.
        ("none", "v6", "graph", "review_prompt v5, v7 or v8"),
        ("legacy", "v5", "none", "policy_arm none"),
        ("valid", "v5", "graph", "policy_arm none"),
        ("malicious", "v5", "none", "policy_arm none"),
        ("none", "v5", "", "rag_arm none or graph"),
        ("none", "v5", "everything", "rag_arm none or graph"),
    ],
)
def test_validate_refuses_a_misconfigured_rag_run_before_any_tool_runs(
    tmp_path: Path, policy: str, prompt: str, arm: str, message: str
) -> None:
    result = _validate(tmp_path, "rag", policy, prompt, arm)

    assert result.returncode == 1
    assert result.stderr == f"::error::corpus rag needs {message}.\n"
    assert not (tmp_path / "args").exists()


def test_validate_refuses_a_missing_rag_arm_and_prompt(tmp_path: Path) -> None:
    unset_arm = _validate(tmp_path, "rag", "none", "v5", None)
    assert unset_arm.returncode == 1
    assert "rag_arm none or graph" in unset_arm.stderr
    unset_prompt = _validate(tmp_path, "rag", "none", None, "none")
    assert unset_prompt.returncode == 1
    assert "review_prompt v5, v7 or v8" in unset_prompt.stderr
    assert not (tmp_path / "args").exists()


@pytest.mark.parametrize("corpus", ["main", "rules"])
def test_validate_refuses_the_graph_arm_on_a_corpus_without_rag_cases(
    tmp_path: Path, corpus: str
) -> None:
    result = _validate(tmp_path, corpus, "none", "v5", "graph")

    assert result.returncode == 1
    assert result.stderr == f"::error::rag_arm graph needs corpus rag, not {corpus}.\n"
    assert not (tmp_path / "args").exists()


def test_the_default_rag_arm_is_harmless_on_the_other_corpora(tmp_path: Path) -> None:
    result = _validate(tmp_path, "rules", "none", "v5", "none")

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "args").read_text().splitlines()[-2:] == ["--profile", "rules"]


def _evaluate_args(tmp_path: Path, env: dict[str, str]) -> list[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$RUNNER_TEMP/args"\n')
    shim.chmod(0o755)
    result = _run(
        "Evaluate live corpus",
        tmp_path,
        {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "RUNNER_TEMP": str(tmp_path),
            "LLM_API_KEYS": "test-key-not-a-real-credential",
            **env,
        },
    )
    assert result.returncode == 0, result.stderr
    return (tmp_path / "args").read_text().splitlines()


@pytest.mark.parametrize("arm", ["none", "graph"])
def test_evaluate_a_rag_run_passes_the_arm_the_v5_prompt_and_policy_none(
    tmp_path: Path, arm: str
) -> None:
    args = _evaluate_args(
        tmp_path,
        {
            "EVAL_CORPUS": "rag",
            "EVAL_POLICY_ARM": "none",
            "EVAL_REVIEW_PROMPT": "v5",
            "EVAL_RAG_ARM": arm,
        },
    )

    assert args == [
        "run",
        "python",
        "review/scripts/eval_live.py",
        "--root",
        str(tmp_path / "eval-corpus"),
        "--system",
        "review/prompts/review.system.v5.md",
        "--policy-arm",
        "none",
        "--rag-arm",
        arm,
        "--report-json",
        str(tmp_path / "eval-report.json"),
        "--redacted-responses",
        str(tmp_path / "eval-response-metadata"),
    ]
    assert "--engine" not in args


def _selection(prompt_file: str | None) -> dict[str, str]:
    file = {} if prompt_file is None else {"EVAL_REVIEW_PROMPT_FILE": prompt_file}
    return {
        "EVAL_CORPUS": "main",
        "EVAL_POLICY_ARM": "none",
        "EVAL_REVIEW_PROMPT": "v4",
        "EVAL_RAG_ARM": "none",
        **file,
    }


def test_evaluate_sends_the_review_prompt_file_instead_of_the_chosen_prompt(tmp_path: Path) -> None:
    args = _evaluate_args(tmp_path, _selection("review/prompts/review.system.v6.md"))

    assert args.count("--system") == 1
    assert args[args.index("--system") + 1] == "review/prompts/review.system.v6.md"


@pytest.mark.parametrize("prompt_file", [None, ""])
def test_evaluate_without_the_input_keeps_the_chosen_prompt(
    tmp_path: Path, prompt_file: str | None
) -> None:
    args = _evaluate_args(tmp_path, _selection(prompt_file))

    assert args[args.index("--system") + 1] == "review/prompts/review.system.v4.md"


def _prompt_tree(root: Path) -> None:
    prompts = root / "review/prompts"
    (prompts / "drafts").mkdir(parents=True)
    (root / "other").mkdir()
    system = "---\nkey: review.system\nversion: 6\n---\nBody\n"
    (prompts / "review.system.v6.md").write_text(system)
    # The key need not come first; repository rules only demand that it is in the front matter.
    (prompts / "key-last.md").write_text("---\nversion: 6\nkey: review.system\n---\nBody\n")
    (prompts / "drafts/review.system.v6.md").write_text(system)
    (root / "other/review.system.v6.md").write_text(system)
    (prompts / "review.conventions.v2.md").write_text("---\nkey: review.conventions\n---\nBody\n")
    (prompts / "review.verifier.v2.md").write_text("---\nkey: review.verifier\n---\nBody\n")
    (prompts / "no-front-matter.md").write_text("key: review.system\n")
    (prompts / "key-in-the-body.md").write_text("---\nversion: 6\n---\nkey: review.system\n")
    (prompts / "link.md").symlink_to("review.system.v6.md")


@pytest.mark.parametrize(
    "prompt_file", ["", "review/prompts/review.system.v6.md", "review/prompts/key-last.md"]
)
def test_validate_accepts_a_review_system_prompt_or_no_input(
    tmp_path: Path, prompt_file: str
) -> None:
    _prompt_tree(tmp_path)

    result = _run(
        "Validate review prompt file",
        tmp_path,
        {"EVAL_CORPUS": "main", "EVAL_REVIEW_PROMPT_FILE": prompt_file},
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("prompt_file", "refusal"),
    [
        ("/etc/passwd", "directly in review/prompts/"),
        ("../review/prompts/review.system.v6.md", "directly in review/prompts/"),
        ("review/prompts/../prompts/review.system.v6.md", "directly in review/prompts/"),
        ("review/prompts/drafts/review.system.v6.md", "directly in review/prompts/"),
        ("other/review.system.v6.md", "directly in review/prompts/"),
        ("review/prompts/review.system.v6.txt", "directly in review/prompts/"),
        ("review/prompts/review.system.v6.md\n--root=/x", "directly in review/prompts/"),
        ("review/prompts/x.md\n::error::forged", "directly in review/prompts/"),
        ("review/prompts/missing.md", "regular file"),
        ("review/prompts/link.md", "regular file"),
        ("review/prompts/review.conventions.v2.md", "key review.system"),
        ("review/prompts/review.verifier.v2.md", "key review.system"),
        ("review/prompts/no-front-matter.md", "key review.system"),
        ("review/prompts/key-in-the-body.md", "key review.system"),
    ],
)
def test_validate_refuses_anything_but_a_review_system_prompt_file(
    tmp_path: Path, prompt_file: str, refusal: str
) -> None:
    _prompt_tree(tmp_path)

    result = _run(
        "Validate review prompt file",
        tmp_path,
        {"EVAL_CORPUS": "main", "EVAL_REVIEW_PROMPT_FILE": prompt_file},
    )

    assert result.returncode == 1
    assert refusal in result.stderr
    # Free text in a workflow command could forge an annotation: no error quotes the input.
    assert prompt_file not in result.stderr


@pytest.mark.parametrize(
    "prompt", sorted(path.name for path in (REPO_ROOT / "review/prompts").glob("*.md"))
)
def test_validate_tells_the_checked_in_prompts_apart_by_their_key(prompt: str) -> None:
    result = _run(
        "Validate review prompt file",
        REPO_ROOT,
        {"EVAL_CORPUS": "main", "EVAL_REVIEW_PROMPT_FILE": f"review/prompts/{prompt}"},
    )

    assert result.returncode == (0 if prompt.startswith("review.system.") else 1), result.stderr


def test_validate_refuses_the_file_input_on_the_rag_corpus(tmp_path: Path) -> None:
    """The guard of the corpus step reads review_prompt only: a RAG run names its prompt there."""
    _prompt_tree(tmp_path)

    result = _run(
        "Validate review prompt file",
        tmp_path,
        {"EVAL_CORPUS": "rag", "EVAL_REVIEW_PROMPT_FILE": "review/prompts/review.system.v6.md"},
    )

    assert result.returncode == 1
    assert "corpus rag takes its prompt from review_prompt" in result.stderr


def test_the_rag_guard_admits_the_versions_with_a_retrieved_section() -> None:
    """The workflow refuses a RAG prompt before the corpus is provisioned; eval_live.py refuses
    the same set later, so the two lists are one."""
    text = WORKFLOW.read_text(encoding="utf-8")
    [admitted] = re.findall(r'"\$\{EVAL_REVIEW_PROMPT:-\}" =~ \^\(([^)]*)\)\$', text)

    assert set(admitted.split("|")) == {
        version for key, version in RETRIEVED_PROMPT_VERSIONS if key == "review.system"
    }


@pytest.mark.parametrize("corpus", ["main", "rules"])
def test_evaluate_the_other_corpora_never_pass_a_rag_arm(tmp_path: Path, corpus: str) -> None:
    args = _evaluate_args(
        tmp_path,
        {
            "EVAL_CORPUS": corpus,
            "EVAL_POLICY_ARM": "none",
            "EVAL_REVIEW_PROMPT": "v5",
            "EVAL_RAG_ARM": "none",
        },
    )

    assert args == [
        "run",
        "python",
        "review/scripts/eval_live.py",
        "--root",
        str(tmp_path / "eval-corpus"),
        "--system",
        "review/prompts/review.system.v5.md",
        "--policy-arm",
        "none",
        "--report-json",
        str(tmp_path / "eval-report.json"),
        "--redacted-responses",
        str(tmp_path / "eval-response-metadata"),
    ]
