"""Aggregated reports of every profile of one uniq QC run."""

from __future__ import annotations

from dataclasses import dataclass, field

from content_factory.schemas.generator.qc_tick_report import QcTickReport


@dataclass(slots=True)
class QcBatchReport:
    """Reports of every profile of one QC run."""

    profiles: list[QcTickReport] = field(default_factory=list)

    @property
    def passed(self) -> int:
        """Return the passed checks across profiles."""
        return sum(report.passed for report in self.profiles)

    @property
    def retried(self) -> int:
        """Return the retried checks across profiles."""
        return sum(report.retried for report in self.profiles)

    @property
    def failed(self) -> int:
        """Return the permanently failed checks across profiles."""
        return sum(report.failed for report in self.profiles)

    def code(self) -> str:
        """Return a short flow result code."""
        if not self.profiles or all(report.due == 0 for report in self.profiles):
            return "qc_idle"
        return "; ".join(report.code() for report in self.profiles if report.due)
