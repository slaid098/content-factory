"""Outcomes of one recipe step tick and its aggregate report."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.cubes.contract import WorkType
from content_factory.schemas.cubes.runner import StepPassReport
from content_factory.schemas.steps.settings import TickOutcome

_EMPTY_REPORT = StepPassReport()


@dataclass(frozen=True, slots=True)
class RecipeStepTick:
    """Outcome of one profile and recipe step inside a tick."""

    profile_id: str
    step: str
    work_type: WorkType
    outcome: TickOutcome
    report: StepPassReport
    scheduled: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class RecipeTickReport:
    """Outcomes of every recipe step touched by one tick."""

    results: tuple[RecipeStepTick, ...] = ()

    @property
    def totals(self) -> StepPassReport:
        """Return the summed pass counters of every step."""
        total = _EMPTY_REPORT
        for item in self.results:
            total = combine_reports(total, item.report)
        return total

    def code(self) -> str:
        """Return the stable outcome code of the whole tick."""
        return self.totals.code


def combine_reports(first: StepPassReport, second: StepPassReport) -> StepPassReport:
    """Sum counters of two passes over the same step."""
    return StepPassReport(
        claimed=first.claimed + second.claimed,
        ok=first.ok + second.ok,
        rejected=first.rejected + second.rejected,
        retry=first.retry + second.retry,
        failed=first.failed + second.failed,
        released=first.released + second.released,
    )


__all__ = ["RecipeStepTick", "RecipeTickReport", "combine_reports"]
