"""Composition of the review of a rules simulation (#311)."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.reviews.application.execute_review import PullRequestMetaSource, ReviewModel
from app.modules.reviews.application.llm import RunCallContext
from app.modules.reviews.application.policy_snapshot import ExecutionProfile
from app.modules.reviews.application.reflection_pass import ReflectionPass
from app.modules.reviews.application.review_rules_simulation import ReviewRulesSimulation
from app.modules.reviews.infrastructure.claim_syntax import TreeSitterClaimSyntaxInspector
from app.modules.reviews.infrastructure.llm.gateway import LlmGateway
from app.modules.reviews.infrastructure.llm.models import GatewayReviewModel, GatewayVerifierModel
from app.modules.reviews.infrastructure.simulation_pins import SqlAlchemySimulationPinsSource
from app.modules.reviews.infrastructure.subprocess_source_parser import SubprocessSourceParser


def build_rules_simulation_review(
    gateway: LlmGateway,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    execution_profile: ExecutionProfile,
) -> ReviewRulesSimulation:
    """``gateway`` is that of ``build_simulation_gateway``: it records the spend of a simulation.

    ``execution_profile`` is the one the worker pins for its runs.
    """

    def models(
        context: RunCallContext, meta: PullRequestMetaSource
    ) -> tuple[ReviewModel, ReflectionPass]:
        return (
            GatewayReviewModel(gateway, context, meta),
            ReflectionPass(GatewayVerifierModel(gateway, context)),
        )

    return ReviewRulesSimulation(
        SqlAlchemySimulationPinsSource(session_factory),
        models,
        execution_profile=execution_profile,
        suggestion_parser=SubprocessSourceParser,
        claim_syntax=TreeSitterClaimSyntaxInspector(),
    )
