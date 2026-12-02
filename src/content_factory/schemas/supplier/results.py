"""Results returned by supplier stages and by one queue tick."""

from __future__ import annotations

from dataclasses import dataclass

from content_factory.schemas.supplier.video import DownloadedVideo, Video


@dataclass(frozen=True, slots=True)
class FilterDecision:
    """Result of applying pre-download filters to a video."""

    approved: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class FilterResult:
    """Counters returned by one filter run.

    ``broken`` is a subset of ``rejected``: rows whose source link is gone for
    good. ``failed`` rows keep their queue status and are retried.
    """

    approved: tuple[Video, ...] = ()
    rejected: int = 0
    failed: int = 0
    broken: int = 0


@dataclass(frozen=True, slots=True)
class DownloadResult:
    """Counters returned by one downloader run.

    ``broken`` is a subset of ``rejected``: rows whose source link is gone
    for good. They never return to the queue.
    """

    downloaded: tuple[DownloadedVideo, ...] = ()
    failed: int = 0
    rejected: int = 0
    broken: int = 0


@dataclass(frozen=True, slots=True)
class FrameBatch:
    """Outcome of checking the frames of downloaded videos.

    ``rejected`` files left the stock with a reason, ``retried`` files went
    back to the queue because the frame model was unavailable.
    """

    rejected: int = 0
    retried: int = 0


@dataclass(frozen=True, slots=True)
class BatchReport:
    """Outcome of one queue-backed supplier tick.

    ``taken`` rows were leased, ``produced`` rows reached a final state and
    ``skipped`` rows returned to the queue. ``failed`` counts permanent row
    failures such as a deleted video, not a crashed tick. ``broken`` counts
    rows rejected because their source link is gone; a wave of them pauses
    downloads.
    """

    taken: int = 0
    produced: int = 0
    skipped: int = 0
    failed: int = 0
    broken: int = 0

    def code(self) -> str:
        """Return a short flow result code."""
        if self.taken == 0:
            return "empty"
        if self.failed and self.produced == self.failed:
            return f"failed:{self.failed}"
        if self.failed:
            return f"partial:{self.produced}/{self.failed}"
        if self.produced == 0:
            return f"skipped:{self.skipped}"
        return f"done:{self.produced}"


@dataclass(frozen=True, slots=True)
class Verdict:
    """One classifier answer about a video.

    ``language_ok`` is false only on an explicit sign of another language;
    ``children``, ``teenagers`` and ``nudity`` are the three content bans. The
    download tick maps these flags to rejection reasons.
    """

    language_ok: bool
    children: bool
    teenagers: bool
    nudity: bool
    reason: str = ""


__all__ = [
    "BatchReport",
    "DownloadResult",
    "FilterDecision",
    "FilterResult",
    "FrameBatch",
    "Verdict",
]
