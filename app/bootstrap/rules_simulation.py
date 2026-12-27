"""Composition of the review of a rules simulation (#311)."""

from __future__ import annotations

from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.reviews.application.execute_review import PullRequestMetaSource, ReviewModel
from app.modules.reviews.application.execute_rules_simulation import ExecuteRulesSimulation
from app.modules.reviews.application.llm import RunCallContext
from app.modules.reviews.application.policy_snapshot import ExecutionProfile
from app.modules.reviews.application.reflection_pass import ReflectionPass
from app.modules.reviews.application.review_rules_simulation import (
    ReviewRulesSimulation,
    SimulationReview,
)
from app.modules.reviews.application.rules_simulation import (
    RulesSimulation,
    RulesSimulationRequest,
)
from app.modules.reviews.application.run_failures import RunFailure
from app.modules.reviews.infrastructure.claim_syntax import TreeSitterClaimSyntaxInspector
from app.modules.reviews.infrastructure.llm.gateway import LlmGateway
from app.modules.reviews.infrastructure.llm.models import GatewayReviewModel, GatewayVerifierModel
from app.modules.reviews.infrastructure.rules_simulation_jobs import (
    SqlAlchemySimulationJobUnitOfWork,
)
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


class _UnconfiguredReview:
    """The review of a worker started without ``LLM_*``, as ``UnconfiguredModel`` is of a run."""

    async def execute(
        self, simulation: RulesSimulation, request: RulesSimulationRequest
    ) -> SimulationReview:
        raise RunFailure("llm_unavailable", "the LLM gateway is not configured")


def build_execute_rules_simulation(
    gateway: LlmGateway | None,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    execution_profile: ExecutionProfile,
) -> ExecuteRulesSimulation:
    """The handler of ``review.simulation``; without a ``gateway`` every simulation fails."""
    return ExecuteRulesSimulation(
        partial(SqlAlchemySimulationJobUnitOfWork, session_factory),
        _UnconfiguredReview()
        if gateway is None
        else build_rules_simulation_review(
            gateway, session_factory, execution_profile=execution_profile
        ),
    )
