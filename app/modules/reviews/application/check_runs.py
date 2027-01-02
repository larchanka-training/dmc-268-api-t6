"""The bot check-run of one Run: target, report and §7 status table (docs/PIPELINE_SPEC.md §7)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from app.modules.reviews.application.run_failures import (
    CONTEXT_DEGRADATION_BASE_TEXTS,
    MAX_ATTEMPTS,
)
from app.modules.reviews.application.verdict import ReviewEvent, Verdict, severity_count_phrase

# PIPELINE_SPEC §7. The size line is only ``diff_too_large``; the other reasons never use it.
SUMMARY_ONLY_LINES = {
    "diff_too_large": "Построчное AI-ревью не выполнено: превышен лимит diff",
    "diff_inventory_incomplete": (
        "Построчное AI-ревью не выполнено: список изменённых файлов неполон"
    ),
    "no_reviewable_files": "Построчное AI-ревью не выполнено: нет проверяемых файлов",
}
_FALLBACK_SUMMARY_ONLY_LINE = "Построчное AI-ревью не выполнено"

_TITLE_KEYWORD_ACTION_HINT = (
    "Чтобы запустить ревью, уберите его из заголовка или перезапустите ревью в портале."
)

# Author-facing texts of the §6 error_code catalog.
_ERROR_TEXTS = {
    "llm_timeout": "Модель не ответила вовремя. Прогон можно перезапустить из UI.",
    "llm_rate_limited": "Провайдер модели ограничил частоту запросов. Перезапустите прогон позже.",
    "llm_payment_required": "AI-ревью временно недоступно.",
    "llm_unavailable": "Провайдер модели недоступен.",
    "llm_invalid_output": "Модель вернула ответ не по контракту.",
    "llm_context_overflow": "PR не помещается в контекст модели.",
    "budget_exceeded": "Превышен лимит стоимости прогона.",
    "deadline_exceeded": "Прогон не уложился в лимит времени.",
    "diff_fetch_failed": "Не удалось получить дифф из GitHub.",
    "bitbucket_fetch_failed": "Не удалось получить данные ревью из Bitbucket.",
    "bitbucket_invalid_response": "Bitbucket вернул некорректные данные для ревью.",
    "commit_messages_fetch_failed": "Не удалось получить сообщения коммитов PR из GitHub.",
    "bitbucket_commit_messages_fetch_failed": (
        "Не удалось получить сообщения коммитов PR из Bitbucket."
    ),
    "github_forbidden": "У GitHub App нет доступа к репозиторию или PR.",
    "bitbucket_source_unavailable": "Нет доступа к исходному fork-репозиторию Bitbucket.",
    "bitbucket_review_limit_exceeded": "PR Bitbucket превышает лимит файлов для ревью.",
    "bitbucket_engine_unsupported": "Выбранный движок ревью не поддерживается Bitbucket.",
    **CONTEXT_DEGRADATION_BASE_TEXTS,
    "github_publish_failed": "GitHub не принял ревью.",
    "publication_outcome_unknown": "Не удалось подтвердить, опубликовано ли ревью в GitHub.",
    "pr_base_changed": (
        "Целевая ветка PR изменилась после запуска ревью. Перезапустите ревью из UI."
    ),
    "too_many_files": (
        "В PR слишком много изменённых файлов (лимит 3 000 для GitHub, "
        "200 для Bitbucket и GitLab). Разбейте PR на меньшие части."
    ),
    "pr_diff_too_large": (
        "Суммарный размер диффа PR превышает допустимый предел "
        "(порог >100 000 строк или >20 MiB патча). Разбейте PR на меньшие части."
    ),
    "lease_expired": "Обработка прервалась 3 раза подряд.",
    "internal_error": "Внутренняя ошибка сервиса.",
    "superseded": "В PR новый коммит — ревью будет для него.",
    "cancelled_by_user": "Прогон отменён из UI.",
    "pr_closed": "PR закрыт.",
    "rule_not_matched": "Целевая ветка PR не подходит под фильтр веток репозитория.",
    "title_keyword_matched": (
        "В заголовке PR найдено стоп-слово из настроек репозитория, ревью пропущено. "
        f"{_TITLE_KEYWORD_ACTION_HINT}"
    ),
    "all_changes_ignored": "Все изменения исключены из AI-ревью.",
    "no_changes": "В PR нет изменённых файлов. Ревью не выполнялось.",
    "policy_document_too_large": (
        "Документ правил превышает 64 КиБ. Ревью не выполнено; уменьшите документ."
    ),
    "policy_document_decode_error": (
        "Документ правил должен быть корректным UTF-8. Исправьте кодировку."
    ),
    "policy_document_control_character": (
        "В документе правил есть недопустимый управляющий символ."
    ),
    "policy_document_type_unsupported": "Документ правил должен быть обычным файлом в Git.",
    "policy_ignore_block_duplicate": "В .review/rules.md допустим один блок review-ignore.",
    "policy_ignore_block_nested": (
        "Блок review-ignore должен быть на верхнем уровне .review/rules.md."
    ),
    "policy_ignore_block_unclosed": "Блок review-ignore в .review/rules.md не закрыт.",
    "policy_ignore_info_invalid": "review-ignore не принимает дополнительные параметры.",
    "policy_ignore_pattern_invalid": "В блоке review-ignore недопустимая маска.",
    "policy_ignore_limit_exceeded": (
        "В блоке review-ignore слишком много масок или слишком длинная маска."
    ),
    "policy_path_invalid": "В изменениях есть недопустимый путь файла.",
    "policy_match_budget_exceeded": (
        "Маски review-ignore слишком дороги в проверке. Упростите политику."
    ),
    "policy_prompt_budget_exceeded": ("Документы правил не помещаются целиком в контекст модели."),
    "policy_access_denied": "Нет доступа к документам правил репозитория.",
    "policy_revision_unavailable": "Закреплённая ревизия правил недоступна.",
    "policy_fetch_transient": "Не удалось прочитать документы правил из GitHub.",
    "policy_rate_limited": "GitHub ограничил частоту запросов при чтении правил.",
    "policy_snapshot_integrity_error": "Снимок правил прогона повреждён или противоречив.",
    "policy_context_violation": "В контекст модели попал запрещённый источник.",
    "budget_paused": "Дневной бюджет исчерпан, ревью на паузе.",
    "rate_limited": (
        "Превышен лимит частоты запусков ревью. "
        "Требуется новый пуш в PR или ручной перезапуск из UI."
    ),
    "verification_context_overflow": "Обязательные данные проверки не помещаются в контекст.",
    "verification_invalid_output": "Проверяющий вернул ответ не по контракту.",
    "verification_unavailable": "Проверяющий временно недоступен.",
    "verification_budget_exceeded": "Бюджета недостаточно для обязательной проверки.",
    "verification_deadline_exceeded": "Недостаточно времени для обязательной проверки.",
}


def failure_reason(error_code: str | None, detail: str | None = None) -> str:
    """The author-facing text of a catalog code and where it happened.

    An unknown code is shown as is. Shared by the check-run and the rules status of a
    repository (#150), so that both say the same thing about one policy error.
    """
    if error_code == "title_keyword_matched" and detail:
        return (
            f"В заголовке PR найдено слово `{detail}` из настроек репозитория, ревью пропущено. "
            f"{_TITLE_KEYWORD_ACTION_HINT}"
        )
    reason = _ERROR_TEXTS.get(error_code or "", error_code or "")
    return f"{reason} Where: {detail}." if detail else reason


@dataclass(frozen=True)
class CheckRunTarget:
    installation_id: int
    repository_full_name: str
    head_sha: str
    run_id: UUID


@dataclass(frozen=True)
class CheckRunView:
    status: str
    conclusion: str | None
    title: str
    summary: str
    # GitHub "View more details" target: the Run page; None leaves the App homepage.
    details_url: str | None = None


@dataclass(frozen=True)
class CheckRunReport:
    """What the check-run shows for the current Run state."""

    target: CheckRunTarget
    state: str
    attempt: int
    error_code: str | None = None
    # Where a policy failure is: document, line and position, limit and actual value.
    error_detail: str | None = None
    verdict: Verdict | None = None
    severity_counts: dict[str, int] = field(default_factory=dict)
    inline_count: int = 0
    body_count: int = 0
    suppressed_count: int = 0
    # Findings stored with ``drop_reason = severity_threshold`` (PIPELINE_SPEC §7, §9).
    below_threshold_count: int = 0
    summary_only: bool = False
    # ``context.build`` reason when the run is summary-only; None keeps the size line.
    summary_reason: str | None = None
    run_url: str | None = None
    provider: str = "github"
    coverage_status: str | None = None
    saved_summary: dict[str, str] | None = None
    # The event this Run's review was posted with (``review.publish``); None never fails.
    review_event: ReviewEvent | None = None


type RunProviderCheckpoint = Callable[[], Awaitable[None]]


class CheckRunGateway(Protocol):
    """Create or update the one check-run with ``external_id = run_id`` (idempotent)."""

    async def upsert(
        self, target: CheckRunTarget, view: CheckRunView, *, checkpoint: RunProviderCheckpoint
    ) -> None: ...


def summary_only_line(reason: str | None) -> str:
    """Check-run line for a summary-only reason. An unnamed flag is the size limit."""
    if reason is None:
        return SUMMARY_ONLY_LINES["diff_too_large"]
    return SUMMARY_ONLY_LINES.get(reason, _FALLBACK_SUMMARY_ONLY_LINE)


def summary_only_reason_of(summary: object) -> str | None:
    """The context.build reason of a summary-only payload, else None."""
    if not isinstance(summary, dict) or summary.get("status") != "summary_only":
        return None
    reason = summary.get("reason")
    return reason if isinstance(reason, str) else None


def is_summary_only_stop(summary: object) -> bool:
    """The stage stop, not a builder payload that still continues to the model.

    Both record ``status == summary_only``; only the stage stop marks
    ``summary_only_stop: True`` (#627). A legacy technical skip keeps the model
    path, so that payload must not publish ``summaryOnly``.
    """
    if not isinstance(summary, dict) or summary.get("status") != "summary_only":
        return False
    return summary.get("summary_only_stop") is True


def _succeeded_conclusion(verdict: Verdict | None, review_event: ReviewEvent | None) -> str:
    """§7: ``failure`` only for a blocking verdict whose review requested changes."""
    if verdict is None:
        return "neutral"
    if verdict == "blocking":
        return "failure" if review_event == "REQUEST_CHANGES" else "neutral"
    return "success"


def check_run_view(report: CheckRunReport) -> CheckRunView:
    link = f"\n\n{report.run_url}" if report.run_url else ""
    if report.state in {"queued", "running", "publishing"}:
        return CheckRunView(
            "in_progress",
            None,
            "AI-ревью выполняется",
            f"попытка {max(report.attempt, 1)} из {MAX_ATTEMPTS}",
            details_url=report.run_url,
        )
    if report.state == "succeeded":
        explanation = (
            ""
            if report.saved_summary is None
            else (f"\n{report.saved_summary['problem']}\n{report.saved_summary['done_well']}")
        )
        if report.summary_only:
            return CheckRunView(
                "completed",
                "neutral",
                "AI-ревью: только сводка",
                f"{summary_only_line(report.summary_reason)}{explanation}{link}",
                details_url=report.run_url,
            )
        counts = severity_count_phrase(report.severity_counts)
        below = (
            f"\nниже порога severity: {report.below_threshold_count}"
            if report.below_threshold_count
            else ""
        )
        title = report.verdict or (
            "нет доступных для анализа изменений"
            if report.coverage_status == "none"
            else "проверка неполная"
        )
        suppressed = (
            f", подавлено дубликатов: {report.suppressed_count}" if report.suppressed_count else ""
        )
        return CheckRunView(
            "completed",
            _succeeded_conclusion(report.verdict, report.review_event),
            f"AI-ревью: {title}",
            f"{counts}\ninline: {report.inline_count}, в теле ревью: {report.body_count}"
            f"{suppressed}{explanation}{below}{link}",
            details_url=report.run_url,
        )
    reason = failure_reason(report.error_code, report.error_detail)
    if report.state == "failed":
        summary = (
            f"{reason}{link}"
            if report.error_code == "llm_payment_required"
            else f"`{report.error_code}`: {reason}{link}"
        )
        return CheckRunView(
            "completed",
            "neutral",
            "AI-ревью не выполнено",
            summary,
            details_url=report.run_url,
        )
    if report.state == "cancelled":
        return CheckRunView(
            "completed",
            "cancelled",
            "AI-ревью отменено",
            reason,
            details_url=report.run_url,
        )
    return CheckRunView(
        "completed",
        "skipped",
        "AI-ревью пропущено",
        reason,
        details_url=report.run_url,
    )
