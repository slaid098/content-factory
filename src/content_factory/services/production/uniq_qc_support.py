"""Small pure helpers and state transitions of the uniq QC service."""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from content_factory.db import generator_runs, uniq, uniq_qc
from content_factory.db.sources import get_source
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.generator.qc_tick_report import QcTickReport
from content_factory.schemas.generator.uniq import ContentIdConfig
from content_factory.schemas.profiles.registry import PipelineBlock, ProfileInfo
from content_factory.schemas.steps.settings import StepName
from content_factory.services.generator import probe as probe_media
from content_factory.services.incidents import record_incident
from content_factory.services.production.uniq import claim_source_path
from content_factory.services.production.uniq_content_id import CONTENT_ID_NOT_CHECKED
from content_factory.services.production.uniq_engine import sha256_file
from content_factory.services.steps import pause_step
from content_factory.utils.filesystem import read_yaml_mapping
from content_factory.utils.profiles import read_profile_content_id

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection

ATTEMPT_LIMIT = 3
COPY_LIMIT = 3
ABSENT = object()
_INCIDENT_CLASS = "uniq_qc_failed"


def output_problem(output: Path, claim: uniq.UniqClaim) -> tuple[bool, str] | None:
    """Return ``(transient, reason)`` when the published MP4 is not the one committed."""
    try:
        if not output.is_file():
            return False, "output uniq пропал после commit"
        if output.stat().st_size <= 0:
            return False, "output uniq пуст"
        digest = sha256_file(output)
    except OSError as ex:
        return True, f"output uniq не читается: {ex}"
    if digest != claim.output_sha256:
        return False, "output_sha256 не совпадает с MP4"
    return None


def source_problem(
    connection: Connection,
    data_dir: Path,
    claim: uniq.UniqClaim,
) -> tuple[bool, str] | None:
    """Return ``(transient, reason)`` when the source identity moved."""
    try:
        source_row = get_source(connection, claim.source_path)
    except ValueError as ex:
        return False, str(ex)
    if source_row is None or source_row.missing_at is not None:
        return False, "источник uniq пропал после render"
    if source_row.sha256 != claim.source_sha256:
        return False, "sha256 источника uniq изменился после render"
    if source_row.use_count < claim.copy_index:
        return False, "use_count источника uniq изменился после render"
    source = claim_source_path(data_dir, claim)
    if source is None or not source.is_file():
        return False, "файл источника uniq пропал после render"
    try:
        digest = sha256_file(source)
    except OSError as ex:
        return True, f"файл источника uniq не читается: {ex}"
    if digest != claim.source_sha256:
        return False, "sha256 файла источника uniq изменился после render"
    return None


def probe_problems(output: object, source: object) -> list[str]:
    """Return the lightweight media inconsistencies of one copy."""
    problems: list[str] = []
    if not bool(getattr(output, "has_video", False)):
        problems.append("output uniq без видео")
    duration = float(getattr(output, "duration", 0.0) or 0.0)
    if duration <= 0:
        problems.append("output uniq без длительности")
    width = int(getattr(output, "width", 0) or 0)
    height = int(getattr(output, "height", 0) or 0)
    if width <= 0 or height <= 0:
        problems.append("output uniq без разрешения")
    frames = getattr(output, "frames", None)
    if frames is None or int(frames) <= 0:
        problems.append("output uniq без числа кадров")
    elif duration > 0:
        fps = int(frames) / duration
        if not 1.0 <= fps <= 240.0:
            problems.append(f"output uniq с неправдоподобным fps {fps:.1f}")
    source_duration = float(getattr(source, "duration", 0.0) or 0.0)
    if source_duration > 0 and duration > 0:
        ratio = duration / source_duration
        if not 0.25 <= ratio <= 4.0:
            problems.append(f"длительность output uniq не согласуется с исходником: {ratio:.2f}")
    if width != int(getattr(source, "width", 0) or 0) or height != int(
        getattr(source, "height", 0) or 0
    ):
        problems.append("разрешение output uniq не совпадает с исходником")
    if bool(getattr(output, "has_audio", False)) != bool(getattr(source, "has_audio", False)):
        problems.append("наличие audio output uniq не совпадает с исходником")
    return problems


def similarity_rejection(
    similarity_original: float,
    similarity_max_sibling: float | None,
    profile: ProfileInfo,
) -> str | None:
    """Return why the measured similarity fails the profile thresholds."""
    thresholds = _profile_content_id(profile)
    if not thresholds.configured:
        return "content_id: у профиля не заданы пороги max_similarity/max_copy_similarity"
    if thresholds.max_similarity is not None and similarity_original > thresholds.max_similarity:
        return (
            f"content_id: similarity к оригиналу {similarity_original:.4f} "
            f"больше порога {thresholds.max_similarity:.4f}"
        )
    if (
        similarity_max_sibling is not None
        and thresholds.max_copy_similarity is not None
        and similarity_max_sibling > thresholds.max_copy_similarity
    ):
        return (
            f"content_id: similarity к соседней копии {similarity_max_sibling:.4f} "
            f"больше порога {thresholds.max_copy_similarity:.4f}"
        )
    return None


def _profile_content_id(profile: ProfileInfo) -> ContentIdConfig:
    """Read the legacy Content ID thresholds of a uniqueization profile."""
    try:
        data = read_yaml_mapping(profile.dir / "profile.yaml", "profile.yaml")
        return read_profile_content_id(data, profile.id)
    except (OSError, ValueError, ProfileError):
        return ContentIdConfig()


def attempt_number(connection: Connection, qc: uniq_qc.UniqQc) -> int:
    """Return the quality attempt number from recorded failures, clamped to 1..3."""
    failed = uniq_qc.failed_attempt_count(connection, qc.profile_id, qc.source_path, qc.copy_index)
    return min(failed + 1, ATTEMPT_LIMIT)


def content_kwargs(
    *,
    content_id_status: object,
    content_id_reason: object,
    similarity_original: object,
    similarity_max_sibling: object,
    check_results: object = ABSENT,
    check_reason: object = ABSENT,
) -> dict[str, object]:
    """Build only the Content ID and check keyword arguments the caller provided."""
    kwargs: dict[str, object] = {}
    if content_id_status is not ABSENT:
        kwargs["content_id_status"] = content_id_status
    if content_id_reason is not ABSENT:
        kwargs["content_id_reason"] = content_id_reason
    if similarity_original is not ABSENT:
        kwargs["similarity_original"] = similarity_original
    if similarity_max_sibling is not ABSENT:
        kwargs["similarity_max_sibling"] = similarity_max_sibling
    if check_results is not ABSENT:
        kwargs["check_results"] = check_results
    if check_reason is not ABSENT:
        kwargs["check_reason"] = check_reason
    return kwargs


def reject_copy_limit(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    now: datetime,
) -> str:
    """Close a copy that would exceed the three accepted copies of its source."""
    reason = f"лимит {COPY_LIMIT} QC-passed копий исходника исчерпан"
    if not uniq_qc.fail_qc(
        connection,
        qc,
        owner=qc.owner,
        claim_run_id=claim.run_id,
        claim_profile=claim.profile_id,
        claim_item=claim.item,
        claim_published_path=claim.published_path or "",
        claim_status=uniq.FAILED,
        reason=reason,
        now=now,
    ):
        return retry_check(connection, qc, "claim uniq сменил item во время QC", now)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        reason=reason,
    ).warning("QC uniq отклонил копию сверх лимита: {}", reason)
    return "failed"


def source_failed(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    reason: str,
    now: datetime,
) -> str:
    """Close the check of a vanished or replaced source without a retry."""
    if not uniq_qc.fail_qc(
        connection,
        qc,
        owner=qc.owner,
        claim_run_id=claim.run_id,
        claim_profile=claim.profile_id,
        claim_item=claim.item,
        claim_published_path=claim.published_path or "",
        claim_status=uniq.SOURCE_FAILED,
        reason=reason,
        now=now,
    ):
        return retry_check(connection, qc, "claim uniq сменил item во время QC", now)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        reason=reason,
    ).warning("QC uniq закрыл копию источника: {}", reason)
    return "failed"


def permanent(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    reason: str,
    now: datetime,
) -> str:
    """Close an unsupported profile/recipe/schema without an automatic retry."""
    if not uniq_qc.fail_qc(
        connection,
        qc,
        owner=qc.owner,
        claim_run_id=claim.run_id,
        claim_profile=claim.profile_id,
        claim_item=claim.item,
        claim_published_path=claim.published_path or "",
        claim_status=uniq.FAILED,
        reason=reason,
        now=now,
    ):
        return retry_check(connection, qc, "claim uniq сменил item во время QC", now)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        reason=reason,
    ).error("QC uniq закрыл копию навсегда: {}", reason)
    return "failed"


def retry_check(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    reason: str,
    now: datetime,
    *,
    content_id_status: object = ABSENT,
    content_id_reason: object = ABSENT,
    similarity_original: object = ABSENT,
    similarity_max_sibling: object = ABSENT,
    check_results: object = ABSENT,
    check_reason: object = ABSENT,
) -> str:
    """Keep the item at ``qc_pending`` and recheck the same artifact later."""
    content = content_kwargs(
        content_id_status=content_id_status,
        content_id_reason=content_id_reason,
        similarity_original=similarity_original,
        similarity_max_sibling=similarity_max_sibling,
        check_results=check_results,
        check_reason=check_reason,
    )
    uniq_qc.retry_check(connection, qc, owner=qc.owner, reason=reason, now=now, **content)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        reason=reason,
    ).info("QC uniq повторит проверку: {}", reason)
    return "retry"


def fail_check(connection: Connection, qc: uniq_qc.UniqQc, reason: str, now: datetime) -> None:
    """Close a QC row whose claim is already terminal."""
    uniq_qc.fail_check(connection, qc, owner=qc.owner, reason=reason, now=now)


def sha256_text(value: str) -> str:
    """Return the SHA-256 of one stored result document."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def with_counts(report: QcTickReport, **counts: int) -> QcTickReport:
    """Return a copy of *report* with one counter increased."""
    return QcTickReport(
        profile_id=report.profile_id,
        due=report.due,
        passed=report.passed + counts.get("passed", 0),
        retried=report.retried + counts.get("retried", 0),
        failed=report.failed + counts.get("failed", 0),
    )


def owner_id() -> str:
    """Return a process-local QC worker identifier."""
    return f"qc:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def release_checked(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    profile: ProfileInfo,
    *,
    published_path: str,
    output: Path,
    output_sha256: str,
    result_sha256: str,
    now: datetime,
    content_id_status: str | None = None,
    content_id_reason: str | None = None,
    similarity_original: float | None = None,
    similarity_max_sibling: float | None = None,
    check_results: str | None = None,
    check_reason: str | None = None,
    probe: Callable[[Path], Any] | None = None,
) -> bool:
    """Release the checked item to the next queue and log the pass."""
    output_info = (probe or probe_media)(output)
    frames = None if output_info is None else output_info.frames
    release = (
        generator_runs.TEXT_READY
        if PipelineBlock.TEXT not in profile.pipeline
        else generator_runs.DOWNLOADED
    )
    attempt_status = "not_checked" if content_id_status == CONTENT_ID_NOT_CHECKED else "passed"
    if not uniq_qc.pass_qc(
        connection,
        qc,
        owner=qc.owner,
        output_sha256=output_sha256,
        result_sha256=result_sha256,
        run_id=claim.run_id,
        profile=claim.profile_id,
        file=claim.item,
        source_path=published_path,
        release_status=release,
        frames=frames,
        now=now,
        source_sha256=claim.source_sha256,
        content_id_status=content_id_status,
        content_id_reason=content_id_reason,
        similarity_original=similarity_original,
        similarity_max_sibling=similarity_max_sibling,
        check_results=check_results,
        check_reason=check_reason,
        attempt=attempt_number(connection, qc),
        attempt_status=attempt_status,
    ):
        return False
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        file=claim.item,
    ).info("QC uniq пройден, item освобождён")
    return True


def probe_problem(
    output: Path,
    claim: uniq.UniqClaim,
    data_dir: Path,
    *,
    probe: Callable[[Path], Any] | None = None,
    ffprobe_available: Callable[[], bool] | None = None,
) -> tuple[bool, str] | None:
    """Read the output and source with ffprobe and compare their facts."""
    available = ffprobe_available or _ffprobe_available
    probe_fn = probe or probe_media
    if not available():
        return True, "ffprobe недоступен для QC uniq"
    output_info = probe_fn(output)
    if output_info is None:
        return False, "output uniq не читается ffprobe"
    source = claim_source_path(data_dir, claim)
    if source is None:
        return False, "файл источника uniq пропал после render"
    source_info = probe_fn(source)
    if source_info is None:
        return True, "источник uniq не читается ffprobe"
    problems = probe_problems(output_info, source_info)
    if problems:
        return False, "; ".join(problems)
    return None


def _ffprobe_available() -> bool:
    """Return whether the host has ffprobe for the light QC read."""
    return shutil.which("ffprobe") is not None


def quality_terminal(
    connection: Connection,
    context: Any,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    reason: str,
    attempt: int,
    now: datetime,
    content: dict[str, object],
) -> str:
    """Fail a copy permanently after the last allowed quality attempt."""
    if not uniq_qc.fail_qc(
        connection,
        qc,
        owner=qc.owner,
        claim_run_id=claim.run_id,
        claim_profile=claim.profile_id,
        claim_item=claim.item,
        claim_published_path=claim.published_path or "",
        claim_status=uniq.FAILED,
        reason=reason,
        now=now,
        attempt=attempt,
        **content,
    ):
        return retry_check(connection, qc, "claim uniq сменил item во время QC", now)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        attempt=attempt,
        reason=reason,
    ).error("QC uniq окончательно отклонил копию после {} попыток: {}", attempt, reason)
    _record_terminal_incident(connection, context, qc, reason, attempt, now)
    return "failed"


def quality_retry(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    reason: str,
    attempt: int,
    now: datetime,
    content: dict[str, object],
) -> str:
    """Return a rejected copy to the producer queue for another attempt."""
    if not uniq_qc.retry_quality(
        connection,
        qc,
        owner=qc.owner,
        claim_run_id=claim.run_id,
        claim_profile=claim.profile_id,
        claim_item=claim.item,
        claim_published_path=claim.published_path or "",
        reason=reason,
        now=now,
        attempt=attempt,
        **content,
    ):
        return retry_check(connection, qc, "claim uniq сменил item во время QC", now)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        attempt=attempt,
        reason=reason,
    ).warning("QC uniq отклонил копию: {}", reason)
    return "retry"


def profile_permanent(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    reason: str,
    now: datetime,
    gate: Any,
    check_results: str | None,
) -> str:
    """Close a copy whose profile check failed permanently."""
    attempt = attempt_number(connection, qc)
    if not uniq_qc.fail_qc(
        connection,
        qc,
        owner=qc.owner,
        claim_run_id=claim.run_id,
        claim_profile=claim.profile_id,
        claim_item=claim.item,
        claim_published_path=claim.published_path or "",
        claim_status=uniq.FAILED,
        reason=reason,
        now=now,
        content_id_status=gate.status,
        content_id_reason=gate.reason,
        similarity_original=gate.similarity_original,
        similarity_max_sibling=gate.similarity_max_sibling,
        check_results=check_results,
        check_reason=reason,
        attempt=attempt,
    ):
        return retry_check(connection, qc, "claim uniq сменил item во время QC", now)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        reason=reason,
    ).error("QC uniq окончательно отклонил копию проверкой: {}", reason)
    return "failed"


def _record_terminal_incident(
    connection: Connection,
    context: Any,
    qc: uniq_qc.UniqQc,
    reason: str,
    attempts: int,
    now: datetime,
) -> None:
    """Record one incident, alert once and pause the profile QC step."""
    metadata = {
        "profile_id": qc.profile_id,
        "source_path": qc.source_path,
        "copy_index": qc.copy_index,
        "attempts": attempts,
        "reason": reason,
    }
    try:
        record_incident(
            error=reason,
            error_class=_INCIDENT_CLASS,
            profile_id=qc.profile_id,
            metadata=metadata,
        )
    except Exception as ex:  # pragma: no cover - record_incident is best effort
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось записать инцидент QC uniq: {}", ex
        )
    if context is None:
        return
    pause_reason = (
        f"копия {qc.copy_index} исходника {qc.source_path} не принята "
        f"за {attempts} попыток: {reason}"
    )
    try:
        pause_step(
            context.data_dir,
            context.profile.id,
            StepName.UNIQ_QC,
            pause_reason,
            config=context.config,
            now=now,
        )
    except Exception as ex:
        logger.bind(
            profile_id=qc.profile_id,
            source=qc.source_path,
            copy_index=qc.copy_index,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось остановить шаг uniq_qc: {}", ex)


__all__ = [
    "ABSENT",
    "ATTEMPT_LIMIT",
    "COPY_LIMIT",
    "attempt_number",
    "content_kwargs",
    "fail_check",
    "output_problem",
    "owner_id",
    "permanent",
    "probe_problem",
    "probe_problems",
    "profile_permanent",
    "quality_retry",
    "quality_terminal",
    "reject_copy_limit",
    "release_checked",
    "retry_check",
    "sha256_text",
    "similarity_rejection",
    "source_failed",
    "source_problem",
    "with_counts",
]
