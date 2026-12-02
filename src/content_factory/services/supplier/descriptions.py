"""Description gate of approved supplier videos.

The text model checks an approved video before the download flow takes it,
so an off-topic description never reaches the stock. The check is independent
of the metadata filter budget: the downloader takes any approved row, and a
skipped description check would let it through.
"""

from __future__ import annotations

from loguru import logger

from content_factory.config.settings import ClassifierSettings, load_classifier_settings
from content_factory.exceptions.errors import SupplierError
from content_factory.exceptions.supplier import LlmError
from content_factory.schemas.supplier.results import Verdict
from content_factory.schemas.supplier.settings import SupplierConfig
from content_factory.schemas.supplier.video import STATUS_APPROVED, Video
from content_factory.services.supplier.classifier import classify_description
from content_factory.services.supplier.repository import Repository


def resolve_classifier(
    settings: ClassifierSettings | None,
    language: str,
) -> tuple[ClassifierSettings, bool]:
    """Resolve the classifier switch and warn once when both checks may not run.

    Args:
        settings: Explicit settings, or ``None`` to read the environment.
        language: Language code used in the warning context.

    Returns:
        The resolved settings and whether the checks may run.
    """
    resolved = settings or load_classifier_settings()
    if resolved.enabled and resolved.api_key is not None:
        return resolved, True
    reason = "CLASSIFIER_ENABLED=false" if not resolved.enabled else "нет OPENAI_API_KEY"
    logger.bind(language=language).warning("Классификатор видео отключён: {}", reason)
    return resolved, False


def description_reason(
    cfg: SupplierConfig,
    video: Video,
    settings: ClassifierSettings,
) -> str | None:
    """Classify one approved video and return its rejection reason.

    Args:
        cfg: Supplier settings of one language.
        video: Approved video with the stored description.
        settings: Classifier settings with the text model.

    Returns:
        The first rejection reason, or ``None`` when the description passes
        or is empty.

    Raises:
        LlmError: The text model is unavailable.
    """
    if not video.description.strip():
        return None
    verdict = classify_description(
        cfg.language,
        video.query,
        video.description,
        settings,
    )
    return _description_reason(verdict)


def check_approved_descriptions(
    cfg: SupplierConfig,
    repo: Repository,
    settings: ClassifierSettings,
    checked: set[str],
) -> int:
    """Check every approved video of the language once.

    The downloader takes any approved video, so limiting this check to the
    remaining filter budget would let unchecked videos into the stock.

    Args:
        cfg: Supplier settings of one language.
        repo: Repository of approved videos.
        settings: Classifier settings with the text model.
        checked: Video ids checked in this run; updated in place.

    Returns:
        Number of videos rejected by their description.
    """
    rejected = 0
    for video in repo.list_videos(STATUS_APPROVED, language=cfg.language):
        if video.video_id in checked:
            continue
        checked.add(video.video_id)
        try:
            reason = description_reason(cfg, video, settings)
        except LlmError as ex:
            logger.bind(
                video_id=video.video_id,
                error=ex,
                error_type=type(ex).__name__,
            ).warning("Не удалось проверить описание {}", video.video_id)
            continue
        if reason is None:
            continue
        try:
            repo.save_rejection(video, reason)
        except SupplierError as ex:
            logger.bind(
                video_id=video.video_id,
                error=ex,
                error_type=type(ex).__name__,
            ).error("Не удалось сохранить отказ {}", video.video_id)
            continue
        rejected += 1
        logger.bind(video_id=video.video_id, reason=reason).info(
            "Видео {} отклонено: {}",
            video.video_id,
            reason,
        )
    return rejected


def _description_reason(verdict: Verdict) -> str | None:
    """Map the description verdict to the first rejection reason."""
    if not verdict.language_ok:
        return "classifier_language"
    if verdict.children:
        return "classifier_children"
    if not verdict.adult:
        return "classifier_adult"
    if verdict.off_topic:
        return "classifier_off_topic"
    return None
