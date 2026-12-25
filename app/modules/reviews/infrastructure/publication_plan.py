"""Validated JSON boundary for the immutable final review publication plan."""

from __future__ import annotations

from typing import Any, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from app.modules.reviews.application.review_output import PublishedFinding

_LEGACY_GITLAB_RANGE_KEYS = (
    "gitlab_old_line_only",
    "gitlab_line_range_start_code",
    "gitlab_line_range_end_code",
    "gitlab_line_range_start_is_added",
    "gitlab_line_range_end_is_added",
    "gitlab_line_range_start_old_line",
    "gitlab_line_range_end_old_line",
)


def _normalize_legacy_finding(item: object) -> object:
    """Fold pre-#298 flat ``gitlab_line_range_*`` / ``gitlab_old_line_only`` JSON keys."""
    if not isinstance(item, dict) or not any(key in item for key in _LEGACY_GITLAB_RANGE_KEYS):
        return item
    normalized = dict(item)
    normalized.pop("gitlab_old_line_only", None)
    start_code = normalized.pop("gitlab_line_range_start_code", None)
    end_code = normalized.pop("gitlab_line_range_end_code", None)
    start_is_added = normalized.pop("gitlab_line_range_start_is_added", None)
    end_is_added = normalized.pop("gitlab_line_range_end_is_added", None)
    start_old_line = normalized.pop("gitlab_line_range_start_old_line", None)
    end_old_line = normalized.pop("gitlab_line_range_end_old_line", None)
    if (
        normalized.get("gitlab_line_range") is None
        and isinstance(start_code, str)
        and isinstance(end_code, str)
    ):
        normalized["gitlab_line_range"] = {
            "start": {
                "line_code": start_code,
                "is_added": start_is_added is True,
                "old_line": start_old_line,
            },
            "end": {
                "line_code": end_code,
                "is_added": end_is_added is True,
                "old_line": end_old_line,
            },
        }
    return normalized


class SavedPublicationPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    head_sha: str
    idempotency_key: str
    review_event: Literal["COMMENT", "REQUEST_CHANGES", "APPROVE"]
    findings_hash: str
    review_body: str
    finding_ids: tuple[UUID, ...]
    findings: tuple[PublishedFinding, ...]

    @model_validator(mode="before")
    @classmethod
    def normalize_legacy_findings(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        raw_findings = value.get("findings")
        if not isinstance(raw_findings, (list, tuple)):
            return value
        return {
            **value,
            "findings": [_normalize_legacy_finding(item) for item in raw_findings],
        }

    @model_validator(mode="after")
    def validate_finding_ids(self) -> Self:
        ids = self.finding_ids
        inline_ids = self.inline_finding_ids
        if (
            len(ids) != len(set(ids))
            or len(inline_ids) != len(set(inline_ids))
            or not set(inline_ids) <= set(ids)
        ):
            raise ValueError("saved publication plan has inconsistent finding IDs")
        return self

    @property
    def inline_finding_ids(self) -> tuple[UUID, ...]:
        return tuple(finding.finding_id for finding in self.findings)

    @classmethod
    def from_json(cls, value: object) -> Self:
        return cls.model_validate(value)

    def to_json(self) -> dict[str, Any]:
        return self.model_dump(mode="json")
