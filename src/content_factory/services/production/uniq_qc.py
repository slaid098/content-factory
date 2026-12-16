"""Independent QC gate between a rendered uniq copy and the local queues.

The external engine returns its own QC document, but CF treats it as opaque.
This service checks the published artifact again on CF terms: the result
contract, ``qc.passed is True``, the exact MP4 hash, the source identity and a
light ``ffprobe`` read. Only a passed row releases the journal item from
``qc_pending``; a transient failure keeps the item where it is and a quality
failure returns both the claim and the item to the producer's retry queue.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from loguru import logger

from content_factory.config.settings import GeneratorSettings, load_generator_settings
from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db import generator_runs, uniq, uniq_qc
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.sources import get_source
from content_factory.db.steps import list_settings
from content_factory.exceptions.generator import (
    ProfileError,
    UniqPermanentError,
    UniqRetryableError,
)
from content_factory.schemas.config.runtime import GeneratorConfig
from content_factory.schemas.database.port import Connection
from content_factory.schemas.generator.qc_summary import QcBatchReport
from content_factory.schemas.generator.qc_tick_report import QcTickReport
from content_factory.schemas.generator.uniq import UniqStatus, qc_passed
from content_factory.schemas.profiles.registry import (
    PipelineBlock,
    ProductionMethod,
    ProfileInfo,
    ProfileType,
)
from content_factory.schemas.steps.settings import (
    StepMode,
    StepName,
    StepSettings,
    TickOutcome,
)
from content_factory.services.generator import parse_names
from content_factory.services.generator import probe as probe_media
from content_factory.services.incidents import record_incident
from content_factory.services.production.uniq import claim_source_path
from content_factory.services.production.uniq_content_id import (
    CONTENT_ID_CHECKED,
    CONTENT_ID_ERROR,
    CONTENT_ID_NOT_CHECKED,
    CONTENT_ID_REJECTED,
    check_content_id,
)
from content_factory.services.production.uniq_engine import (
    read_result,
    sha256_file,
    validate_completed,
)
from content_factory.services.profiles import list_profiles, resolve_profile_name
from content_factory.services.steps import pause_step
from content_factory.services.steps.service import record_tick

QC_LEASE_SECONDS = 600
"""How long one claimed QC check belongs to its worker."""

_QUEUE_LIMIT = 50
_PASSED = "passed"
_RETRY = "retry"
_FAILED = "failed"
_ATTEMPT_LIMIT = 3
_INCIDENT_CLASS = "uniq_qc_failed"
_ABSENT = object()


@dataclass(frozen=True, slots=True)
class _ContentIdGate:
    """Decision of the Content ID gate for one checked copy."""

    accepted: bool
    transient: bool
    status: str | None
    reason: str | None
    similarity_original: float | None = None
    similarity_max_sibling: float | None = None


@dataclass(frozen=True, slots=True)
class _CheckContext:
    """Runtime dependencies shared by every check of one QC run."""

    data_dir: Path
    profile: ProfileInfo
    config: GeneratorConfig
    settings: GeneratorSettings
    allow_unchecked_content_id: bool


def is_qc_profile(profile: ProfileInfo) -> bool:
    """Return whether a registry profile belongs to the QC lane.

    The identity is exact: only a ``shorts + uniqueization`` profile with both
    the ``uniq`` and ``qc`` blocks may be checked. Generation, programmatic and
    profiles without a QC block never enter this flow.
    """
    return (
        profile.profile_type is ProfileType.SHORTS
        and profile.method is ProductionMethod.UNIQUEIZATION
        and PipelineBlock.UNIQ in profile.pipeline
        and PipelineBlock.QC in profile.pipeline
    )


def qc_profiles(data_dir: Path) -> tuple[ProfileInfo, ...]:
    """Return every registry profile that takes part in the QC gate."""
    return tuple(profile for profile in list_profiles(data_dir) if is_qc_profile(profile))


def resolve_profiles(data_dir: Path, value: str) -> tuple[ProfileInfo, ...]:
    """Resolve explicit flow names against the QC lane.

    Raises:
        ProfileError: A name is missing, ambiguous or names a profile outside
            the ``shorts + uniqueization`` QC lane.
    """
    names = parse_names(value)
    profiles = list_profiles(data_dir)
    resolved: list[ProfileInfo] = []
    for name in names:
        profile = resolve_profile_name(profiles, name)
        if not is_qc_profile(profile):
            raise ProfileError(
                f"профиль {profile.id} не участвует в QC уникализации: "
                f"{profile.profile_type.value}/{profile.method.value}"
            )
        resolved.append(profile)
    return tuple(resolved)


def scheduled_profiles(data_dir: Path, config: GeneratorConfig) -> tuple[ProfileInfo, ...]:
    """Return the QC profiles whose step is ``auto``.

    A missing settings row is manual, so a scheduled tick never starts a new
    profile by default. The caller passes the runtime generator config only to
    fill those defaults.
    """
    profiles = qc_profiles(data_dir)
    if not profiles:
        return ()
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        settings = list_settings(
            connection,
            (profile.id for profile in profiles),
            StepName.UNIQ_QC,
            config,
        )
    finally:
        connection.close()
    return tuple(profile for profile in profiles if settings[profile.id].mode is StepMode.AUTO)


def run_qc(
    data_dir: Path,
    profiles: tuple[ProfileInfo, ...],
    *,
    config: GeneratorConfig,
    now: datetime,
    scheduled: bool,
    allow_unchecked_content_id: bool = False,
    generator_settings: GeneratorSettings | None = None,
) -> QcBatchReport:
    """Claim and check the due rows of *profiles*.

    A manual run checks the named profiles regardless of their mode. A
    scheduled run records its guard outcome; a manual run does not advance the
    scheduled tick counters.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.
        profiles: Registry profiles selected by the caller.
        config: Runtime generator config used for default step settings.
        now: Current aware UTC time used for the leases.
        scheduled: Whether this run came from the scheduler.

    Returns:
        Counters of every profile.
    """
    batch = QcBatchReport()
    if not profiles:
        return batch
    owner = _owner()
    generator = generator_settings or load_generator_settings()
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        settings = list_settings(
            connection,
            (profile.id for profile in profiles),
            StepName.UNIQ_QC,
            config,
        )
        for profile in profiles:
            context = _CheckContext(
                data_dir=data_dir,
                profile=profile,
                config=config,
                settings=generator,
                allow_unchecked_content_id=allow_unchecked_content_id,
            )
            try:
                due = uniq_qc.claim_due(
                    connection,
                    owner=owner,
                    now=now,
                    lease_seconds=QC_LEASE_SECONDS,
                    profiles=(profile.id,),
                    limit=_QUEUE_LIMIT,
                )
                report = QcTickReport(profile_id=profile.id, due=len(due))
                for qc in due:
                    status = _check_one(connection, context, qc, now)
                    if status == _PASSED:
                        report = _with(report, passed=1)
                    elif status == _FAILED:
                        report = _with(report, failed=1)
                    else:
                        report = _with(report, retried=1)
            except Exception as ex:
                if scheduled:
                    _record_failed(connection, settings[profile.id], now, ex)
                raise
            batch.profiles.append(report)
            if scheduled:
                record_tick(connection, settings[profile.id], report.outcome(), now=now)
    finally:
        connection.close()
    return batch


def _record_failed(
    connection: Connection,
    settings: StepSettings,
    now: datetime,
    error: BaseException,
) -> None:
    """Record a failed scheduled QC tick without masking the original error.

    The guard of the QC step is independent of render, text and assembly: a
    broken check stops only ``uniq_qc`` of this profile and leaves the other
    steps running. A failure of the counter write itself is logged, and the
    original exception still reaches the flow.
    """
    try:
        connection.rollback()
        record_tick(
            connection,
            settings,
            TickOutcome.FAILED,
            now=now,
            error=f"{type(error).__name__}: {error}",
        )
    except Exception as record_error:
        logger.bind(
            profile_id=settings.profile_id,
            step=settings.step.value,
            error=record_error,
            error_type=type(record_error).__name__,
        ).error("Не удалось записать ошибку тика QC uniq профиля {}", settings.profile_id)


def _check_one(
    connection: Connection,
    context: _CheckContext,
    qc: uniq_qc.UniqQc,
    now: datetime,
) -> str:
    """Check one claimed row and apply its transition."""
    try:
        return _check(connection, context, qc, now)
    except (OSError, DatabaseError) as ex:
        logger.bind(
            profile_id=qc.profile_id,
            source=qc.source_path,
            copy_index=qc.copy_index,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("QC uniq не смог прочитать артефакт: {}", ex)
        return _retry_check(connection, qc, str(ex), now)


def _check(
    connection: Connection,
    context: _CheckContext,
    qc: uniq_qc.UniqQc,
    now: datetime,
) -> str:
    """Run the contract, hash, identity, probe and Content ID checks of one row."""
    data_dir = context.data_dir
    claim = uniq.read_claim(connection, qc.profile_id, qc.source_path, qc.copy_index)
    if claim is None:
        return _retry_check(connection, qc, "claim uniq не найден", now)
    if claim.status in (uniq.FAILED, uniq.SOURCE_FAILED):
        _fail_check(connection, qc, f"claim uniq уже закрыт: {claim.status}", now)
        return _FAILED
    if claim.status != uniq.COMPLETED:
        return _retry_check(connection, qc, f"claim uniq в статусе {claim.status}", now)
    published_path, published_result_path = claim.published_path, claim.published_result_path
    if not published_path or not published_result_path:
        return _retry_check(connection, qc, "claim uniq без опубликованного артефакта", now)
    output_sha256 = claim.output_sha256
    result_json = claim.result_json
    if not output_sha256 or result_json is None:
        return _retry_check(connection, qc, "claim uniq без хешей результата", now)
    output = Path(published_path)
    ok, value = _checked_result(
        connection,
        context,
        qc,
        claim,
        output=output,
        result_path=Path(published_result_path),
        result_json=result_json,
        now=now,
    )
    if not ok:
        return value
    problem = _output_problem(output, claim) or _probe_problem(output, claim, data_dir)
    if problem is not None:
        transient, reason = problem
        if transient:
            return _retry_check(connection, qc, reason, now)
        return _quality(connection, qc, claim, reason, now, context=context)
    source_problem = _source_problem(connection, data_dir, claim)
    if source_problem is not None:
        transient, reason = source_problem
        if transient:
            return _retry_check(connection, qc, reason, now)
        return _source_failed(connection, qc, claim, reason, now)
    gate = _content_id_gate(connection, context, qc, claim, output)
    if not gate.accepted:
        reason = gate.reason or "content_id не принял копию"
        if gate.transient:
            return _retry_check(
                connection,
                qc,
                reason,
                now,
                content_id_status=gate.status,
                content_id_reason=reason,
                similarity_original=gate.similarity_original,
                similarity_max_sibling=gate.similarity_max_sibling,
            )
        return _quality(
            connection,
            qc,
            claim,
            reason,
            now,
            context=context,
            content_id_status=gate.status,
            content_id_reason=reason,
            similarity_original=gate.similarity_original,
            similarity_max_sibling=gate.similarity_max_sibling,
        )
    if not _release_checked(
        connection,
        qc,
        claim,
        context.profile,
        published_path=published_path,
        output=output,
        output_sha256=output_sha256,
        result_sha256=value,
        now=now,
        content_id_status=gate.status,
        content_id_reason=gate.reason,
        similarity_original=gate.similarity_original,
        similarity_max_sibling=gate.similarity_max_sibling,
    ):
        return _retry_check(
            connection,
            qc,
            "не удалось освободить item QC",
            now,
            content_id_status=gate.status,
            content_id_reason=gate.reason,
            similarity_original=gate.similarity_original,
            similarity_max_sibling=gate.similarity_max_sibling,
        )
    _record_passed_attempt(
        connection,
        qc,
        content_id_status=gate.status,
        content_id_reason=gate.reason,
        similarity_original=gate.similarity_original,
        similarity_max_sibling=gate.similarity_max_sibling,
        now=now,
    )
    return _PASSED


def _checked_result(
    connection: Connection,
    context: _CheckContext,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    *,
    output: Path,
    result_path: Path,
    result_json: str,
    now: datetime,
) -> tuple[bool, str]:
    """Return the checked result hash, or a ``False`` flag and the transition."""
    try:
        raw = result_path.read_bytes()
    except OSError as ex:
        return False, _retry_check(connection, qc, f"result uniq не читается: {ex}", now)
    result_sha256 = hashlib.sha256(raw).hexdigest()
    if qc.result_sha256 is not None and qc.result_sha256 != result_sha256:
        return False, _quality(
            connection, qc, claim, "result uniq заменён после commit", now, context=context
        )
    if _sha256_text(result_json) != result_sha256:
        return False, _quality(
            connection, qc, claim, "result uniq не совпадает с claim", now, context=context
        )
    try:
        model, _raw = read_result(result_path)
    except UniqPermanentError as ex:
        return False, _permanent(connection, qc, claim, str(ex), now)
    except UniqRetryableError as ex:
        return False, _quality(connection, qc, claim, str(ex), now, context=context)
    if qc.output_sha256 is not None and qc.output_sha256 != claim.output_sha256:
        return False, _quality(
            connection, qc, claim, "output_sha256 QC не совпадает с claim", now, context=context
        )
    try:
        validate_completed(model, output)
    except UniqPermanentError as ex:
        return False, _permanent(connection, qc, claim, str(ex), now)
    except UniqRetryableError as ex:
        return False, _quality(connection, qc, claim, str(ex), now, context=context)
    if model.status is not UniqStatus.COMPLETED:
        return False, _quality(
            connection,
            qc,
            claim,
            "движок uniq вернул незавершённый результат",
            now,
            context=context,
        )
    if not qc_passed(model):
        return False, _quality(
            connection, qc, claim, "QC движка uniq не пройден", now, context=context
        )
    return True, result_sha256


def _release_checked(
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
) -> bool:
    """Release the checked item to the next queue and log the pass."""
    output_info = probe_media(output)
    frames = None if output_info is None else output_info.frames
    release = (
        generator_runs.TEXT_READY
        if PipelineBlock.TEXT not in profile.pipeline
        else generator_runs.DOWNLOADED
    )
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
        content_id_status=content_id_status,
        content_id_reason=content_id_reason,
        similarity_original=similarity_original,
        similarity_max_sibling=similarity_max_sibling,
    ):
        return False
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        file=claim.item,
    ).info("QC uniq пройден, item освобождён")
    return True


def _output_problem(output: Path, claim: uniq.UniqClaim) -> tuple[bool, str] | None:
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


def _source_problem(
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


def _probe_problem(
    output: Path,
    claim: uniq.UniqClaim,
    data_dir: Path,
) -> tuple[bool, str] | None:
    """Read the output and source with ffprobe and compare their facts."""
    if not _ffprobe_available():
        return True, "ffprobe недоступен для QC uniq"
    output_info = probe_media(output)
    if output_info is None:
        return False, "output uniq не читается ffprobe"
    source = claim_source_path(data_dir, claim)
    if source is None:
        return False, "файл источника uniq пропал после render"
    source_info = probe_media(source)
    if source_info is None:
        return True, "источник uniq не читается ffprobe"
    problems = _probe_problems(output_info, source_info)
    if problems:
        return False, "; ".join(problems)
    return None


def _ffprobe_available() -> bool:
    """Return whether the host has ffprobe for the light QC read."""
    return shutil.which("ffprobe") is not None


def _probe_problems(output: object, source: object) -> list[str]:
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


def _quality(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    reason: str,
    now: datetime,
    *,
    context: _CheckContext | None = None,
    content_id_status: object = _ABSENT,
    content_id_reason: object = _ABSENT,
    similarity_original: object = _ABSENT,
    similarity_max_sibling: object = _ABSENT,
) -> str:
    """Count a rejected copy attempt and retry or fail it after the third."""
    content = _content_kwargs(
        content_id_status=content_id_status,
        content_id_reason=content_id_reason,
        similarity_original=similarity_original,
        similarity_max_sibling=similarity_max_sibling,
    )
    failed = uniq_qc.failed_attempt_count(connection, qc.profile_id, qc.source_path, qc.copy_index)
    attempt = failed + 1
    if attempt >= _ATTEMPT_LIMIT:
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
            **content,
        ):
            return _retry_check(connection, qc, "claim uniq сменил item во время QC", now)
        _record_failed_attempt(
            connection,
            qc,
            attempt=attempt,
            reason=reason,
            content=content,
            now=now,
        )
        logger.bind(
            profile_id=qc.profile_id,
            source=qc.source_path,
            copy_index=qc.copy_index,
            attempt=attempt,
            reason=reason,
        ).error("QC uniq окончательно отклонил копию после {} попыток: {}", attempt, reason)
        _record_terminal_incident(connection, context, qc, reason, attempt, now)
        return _FAILED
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
        **content,
    ):
        return _retry_check(connection, qc, "claim uniq сменил item во время QC", now)
    _record_failed_attempt(
        connection,
        qc,
        attempt=attempt,
        reason=reason,
        content=content,
        now=now,
    )
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        attempt=attempt,
        reason=reason,
    ).warning("QC uniq отклонил копию: {}", reason)
    return _RETRY


def _content_id_gate(
    connection: Connection,
    context: _CheckContext,
    qc: uniq_qc.UniqQc,
    claim: uniq.UniqClaim,
    output: Path,
) -> _ContentIdGate:
    """Compare the copy with its source and accepted siblings via Content ID."""
    source = claim_source_path(context.data_dir, claim)
    if source is None or not source.is_file():
        return _ContentIdGate(
            False,
            True,
            CONTENT_ID_ERROR,
            "файл источника uniq недоступен для Content ID",
        )
    settings = context.settings
    try:
        verdict = check_content_id(
            settings.content_id_executable,
            original=source,
            candidate=output,
            timeout=settings.content_id_timeout,
            cwd=settings.uniq_cwd,
        )
    except UniqRetryableError as ex:
        return _ContentIdGate(False, True, CONTENT_ID_ERROR, str(ex))
    if not verdict.checked:
        reason = verdict.reason or "content_id_engine_not_connected"
        if context.allow_unchecked_content_id:
            return _ContentIdGate(True, False, CONTENT_ID_NOT_CHECKED, reason)
        return _ContentIdGate(False, True, CONTENT_ID_NOT_CHECKED, reason)
    similarity_original = verdict.similarity
    if similarity_original is None:  # pragma: no cover - validate_verdict guarantees it
        return _ContentIdGate(False, True, CONTENT_ID_ERROR, "content-id не вернул similarity")
    siblings = uniq_qc.passed_siblings(
        connection,
        profile_id=qc.profile_id,
        source_path=qc.source_path,
        source_sha256=claim.source_sha256,
        copy_index=qc.copy_index,
    )
    similarity_max_sibling: float | None = None
    for sibling in siblings:
        try:
            sibling_verdict = check_content_id(
                settings.content_id_executable,
                original=Path(sibling),
                candidate=output,
                timeout=settings.content_id_timeout,
                cwd=settings.uniq_cwd,
            )
        except UniqRetryableError as ex:
            return _ContentIdGate(
                False,
                True,
                CONTENT_ID_ERROR,
                str(ex),
                similarity_original=similarity_original,
                similarity_max_sibling=similarity_max_sibling,
            )
        if not sibling_verdict.checked or sibling_verdict.similarity is None:
            return _ContentIdGate(
                False,
                True,
                CONTENT_ID_NOT_CHECKED,
                sibling_verdict.reason or "content-id не проверил соседнюю копию",
                similarity_original=similarity_original,
                similarity_max_sibling=similarity_max_sibling,
            )
        if similarity_max_sibling is None or sibling_verdict.similarity > similarity_max_sibling:
            similarity_max_sibling = sibling_verdict.similarity
    rejection = _similarity_rejection(
        similarity_original,
        similarity_max_sibling,
        context.profile,
    )
    if rejection is not None:
        return _ContentIdGate(
            False,
            False,
            CONTENT_ID_REJECTED,
            rejection,
            similarity_original,
            similarity_max_sibling,
        )
    return _ContentIdGate(
        True,
        False,
        CONTENT_ID_CHECKED,
        verdict.reason,
        similarity_original,
        similarity_max_sibling,
    )


def _similarity_rejection(
    similarity_original: float,
    similarity_max_sibling: float | None,
    profile: ProfileInfo,
) -> str | None:
    """Return why the measured similarity fails the profile thresholds."""
    thresholds = profile.content_id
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


def _record_passed_attempt(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    *,
    content_id_status: str | None,
    content_id_reason: str | None,
    similarity_original: float | None,
    similarity_max_sibling: float | None,
    now: datetime,
) -> None:
    """Store the compact attempt record of an accepted copy, best effort."""
    status = CONTENT_ID_NOT_CHECKED if content_id_status == CONTENT_ID_NOT_CHECKED else "passed"
    try:
        failed = uniq_qc.failed_attempt_count(
            connection, qc.profile_id, qc.source_path, qc.copy_index
        )
        uniq_qc.record_attempt(
            connection,
            profile_id=qc.profile_id,
            source_path=qc.source_path,
            copy_index=qc.copy_index,
            attempt=failed + 1,
            status=status,
            reason=content_id_reason,
            similarity_original=similarity_original,
            similarity_max_sibling=similarity_max_sibling,
            now=now,
        )
    except DatabaseError as ex:
        logger.bind(
            profile_id=qc.profile_id,
            source=qc.source_path,
            copy_index=qc.copy_index,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось записать попытку uniq: {}", ex)


def _record_failed_attempt(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    *,
    attempt: int,
    reason: str,
    content: dict[str, object],
    now: datetime,
) -> None:
    """Store the compact attempt record of a rejected copy, best effort."""
    similarity_original = _similarity_value(
        content.get("similarity_original", _ABSENT), qc.similarity_original
    )
    similarity_max_sibling = _similarity_value(
        content.get("similarity_max_sibling", _ABSENT), qc.similarity_max_sibling
    )
    try:
        uniq_qc.record_attempt(
            connection,
            profile_id=qc.profile_id,
            source_path=qc.source_path,
            copy_index=qc.copy_index,
            attempt=attempt,
            status="failed",
            reason=reason,
            similarity_original=similarity_original,
            similarity_max_sibling=similarity_max_sibling,
            now=now,
        )
    except DatabaseError as ex:
        logger.bind(
            profile_id=qc.profile_id,
            source=qc.source_path,
            copy_index=qc.copy_index,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Не удалось записать попытку uniq: {}", ex)


def _similarity_value(value: object, fallback: float | None) -> float | None:
    """Return a stored similarity value or the QC row fallback."""
    if value is _ABSENT:
        return fallback
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None if value is None else fallback
    return float(value)


def _record_terminal_incident(
    connection: Connection,
    context: _CheckContext | None,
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


def _content_kwargs(
    *,
    content_id_status: object,
    content_id_reason: object,
    similarity_original: object,
    similarity_max_sibling: object,
) -> dict[str, object]:
    """Build only the Content ID keyword arguments the caller provided."""
    kwargs: dict[str, object] = {}
    if content_id_status is not _ABSENT:
        kwargs["content_id_status"] = content_id_status
    if content_id_reason is not _ABSENT:
        kwargs["content_id_reason"] = content_id_reason
    if similarity_original is not _ABSENT:
        kwargs["similarity_original"] = similarity_original
    if similarity_max_sibling is not _ABSENT:
        kwargs["similarity_max_sibling"] = similarity_max_sibling
    return kwargs


def _source_failed(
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
        return _retry_check(connection, qc, "claim uniq сменил item во время QC", now)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        reason=reason,
    ).warning("QC uniq закрыл копию источника: {}", reason)
    return _FAILED


def _permanent(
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
        return _retry_check(connection, qc, "claim uniq сменил item во время QC", now)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        reason=reason,
    ).error("QC uniq закрыл копию навсегда: {}", reason)
    return _FAILED


def _retry_check(
    connection: Connection,
    qc: uniq_qc.UniqQc,
    reason: str,
    now: datetime,
    *,
    content_id_status: object = _ABSENT,
    content_id_reason: object = _ABSENT,
    similarity_original: object = _ABSENT,
    similarity_max_sibling: object = _ABSENT,
) -> str:
    """Keep the item at ``qc_pending`` and recheck the same artifact later."""
    content = _content_kwargs(
        content_id_status=content_id_status,
        content_id_reason=content_id_reason,
        similarity_original=similarity_original,
        similarity_max_sibling=similarity_max_sibling,
    )
    uniq_qc.retry_check(connection, qc, owner=qc.owner, reason=reason, now=now, **content)
    logger.bind(
        profile_id=qc.profile_id,
        source=qc.source_path,
        copy_index=qc.copy_index,
        reason=reason,
    ).info("QC uniq повторит проверку: {}", reason)
    return _RETRY


def _fail_check(connection: Connection, qc: uniq_qc.UniqQc, reason: str, now: datetime) -> None:
    """Close a QC row whose claim is already terminal."""
    uniq_qc.fail_check(connection, qc, owner=qc.owner, reason=reason, now=now)


def _sha256_text(value: str) -> str:
    """Return the SHA-256 of one stored result document."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _with(report: QcTickReport, **counts: int) -> QcTickReport:
    """Return a copy of *report* with one counter increased."""
    return QcTickReport(
        profile_id=report.profile_id,
        due=report.due,
        passed=report.passed + counts.get("passed", 0),
        retried=report.retried + counts.get("retried", 0),
        failed=report.failed + counts.get("failed", 0),
    )


def _owner() -> str:
    """Return a process-local QC worker identifier."""
    return f"qc:{os.getpid()}:{uuid.uuid4().hex[:8]}"


__all__ = [
    "QC_LEASE_SECONDS",
    "QcBatchReport",
    "QcTickReport",
    "is_qc_profile",
    "qc_profiles",
    "resolve_profiles",
    "run_qc",
    "scheduled_profiles",
]
