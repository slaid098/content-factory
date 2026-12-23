"""Independent uniq production step backed by the external render engine.

The producer owns the profile source, the logical copy index and the attempt.
It claims one source copy in the database, renders it in a per-attempt
directory, validates the engine result and only then atomically publishes the
MP4 and its result into ``run_dir/source``. The engine owns effects, seeds,
ranges and QC and is treated as a black box.
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME, SOURCES_DIR
from content_factory.db import uniq, uniq_qc
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.sources import get_source, is_source_path, mark_missing
from content_factory.exceptions.generator import (
    ProfileError,
    UniqPermanentError,
    UniqRetryableError,
    UniqSourceError,
)
from content_factory.schemas.generator.pipeline import (
    Artifact,
    ArtifactKind,
    Layer,
    PipelineContext,
)
from content_factory.schemas.generator.uniq import RenderedCopy, UniqStatus
from content_factory.schemas.profiles.registry import PipelineBlock, ProductionMethod, ProfileType
from content_factory.services.generator import probe as probe_media
from content_factory.services.production.paths import context_run_dir
from content_factory.services.production.uniq_engine import (
    classify_status,
    failure_text,
    read_result,
    run_engine,
    sha256_file,
    validate_completed,
)
from content_factory.utils.filesystem import read_yaml_mapping
from content_factory.utils.profiles import read_profile_engine_profile
from content_factory.utils.run_id import profile_slug

_SOURCE_DIR = "source"
_RESULT_SUFFIX = ".uniq.json"
_OUTPUT_NAME = "output.mp4"
_RESULT_NAME = "result.json"
_QUARANTINE_DIR = ".quarantine"
_MEDIA_TYPE = "video/mp4"


class UniqProducer:
    """Render unique copies of profile sources with the external engine."""

    supported_outputs = frozenset({ArtifactKind.VIDEO})

    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        """Store the clock of claim transitions.

        Args:
            clock: Aware UTC time source; defaults to :func:`datetime.now`.
                Every claim, lease and journal transition asks it again, so a
                long run never reuses its start moment as the current time.
        """
        self._clock = _utcnow if clock is None else clock

    def plan_layer(self, layer: Layer, context: PipelineContext) -> tuple[Artifact, ...]:
        """Plan item names without touching the cursor or creating directories."""
        return _plan_layer(layer, context)

    def produce_layer(
        self,
        layer: Layer,
        inputs: tuple[Artifact, ...],
        context: PipelineContext,
    ) -> tuple[Artifact, ...]:
        """Render one claimed copy per planned item and publish valid outputs."""
        del inputs
        planned = context.planned.get(layer.name)
        artifacts: list[Artifact] = []
        seen: set[str] = set()
        connection = connect(context.data_dir / DB_DIR / DB_FILENAME)
        try:
            for profile in context.profiles:
                info = _profile_info(profile, context)
                run_dir = context_run_dir(context, info.language, profile_slug(profile))
                names = _planned_names(planned, profile.name, run_dir, context)
                for filename in names:
                    artifacts.append(
                        self._produce_item(
                            connection,
                            context,
                            profile.name,
                            info.language,
                            filename,
                            run_dir,
                            seen,
                        )
                    )
        finally:
            connection.close()
        return tuple(artifacts)

    def _produce_item(
        self,
        connection: Any,
        context: PipelineContext,
        profile: str,
        language: str,
        filename: str,
        run_dir: Path,
        seen: set[str],
    ) -> Artifact:
        """Claim, render and publish one item; failures stay on the artifact."""
        source_dir = run_dir / _SOURCE_DIR
        attempt_root = _attempt_root(context, run_dir, filename)
        now = self._clock()
        claim = self._claim(
            connection, context, profile, language, filename, attempt_root, seen, source_dir
        )
        if isinstance(claim, Artifact):
            return claim
        seen.add(claim.source_path)
        try:
            return self._publish_claim(
                connection,
                context,
                claim,
                language,
                profile,
                filename,
                source_dir,
                now,
            )
        except UniqSourceError as ex:
            return self._source_failure(connection, claim, profile, filename, source_dir, ex)
        except UniqPermanentError as ex:
            return self._permanent_failure(connection, claim, profile, filename, source_dir, ex)
        except UniqRetryableError as ex:
            return self._retry_failure(
                connection,
                claim,
                profile,
                filename,
                source_dir,
                ex,
                "Uniq повторит попытку",
            )
        except (OSError, ValueError) as ex:
            return self._retry_failure(
                connection,
                claim,
                profile,
                filename,
                source_dir,
                ex,
                "Uniq не опубликовал копию",
            )

    def _claim(
        self,
        connection: Any,
        context: PipelineContext,
        profile: str,
        language: str,
        filename: str,
        attempt_root: Path,
        seen: set[str],
        source_dir: Path,
    ) -> uniq.UniqClaim | Artifact:
        """Claim one source or return the retry artifact of an empty queue."""
        try:
            claim = uniq.claim_next(
                connection,
                language=language,
                profile_id=profile,
                owner=_owner(),
                now=self._clock(),
                lease_seconds=context.settings.uniq_lease_seconds,
                item=filename,
                run_id=context.run_id,
                attempt_root=attempt_root,
                exclude_sources=frozenset(seen),
            )
        except DatabaseError as ex:
            logger.bind(profile=profile, error=ex, error_type=type(ex).__name__).warning(
                "Не удалось захватить источник uniq профиля {}", profile
            )
            return _artifact(filename, profile, source_dir, _meta("retry", error=str(ex)))
        if claim is None:
            return _artifact(
                filename,
                profile,
                source_dir,
                _meta("retry", error="нет доступных источников uniq"),
            )
        return claim

    def _publish_claim(
        self,
        connection: Any,
        context: PipelineContext,
        claim: uniq.UniqClaim,
        language: str,
        profile: str,
        filename: str,
        source_dir: Path,
        now: datetime,
    ) -> Artifact:
        """Render, publish and journal one claimed copy."""
        copy = self._copy(connection, context, claim, language, profile, source_dir, now)
        frames = _rendered_frames(copy)
        published, published_result = _publish_copy(copy, source_dir, filename)
        if not self._commit(
            connection,
            context,
            claim,
            published,
            published_result,
            copy,
            self._clock(),
        ):
            uniq.invalidate_claim(
                connection,
                claim,
                error="источник изменился во время render",
                now=self._clock(),
            )
            return _artifact(
                filename,
                profile,
                published,
                _meta(
                    "retry",
                    error="источник изменился во время render",
                    source=claim.source_path,
                ),
            )
        _journal(
            context,
            profile,
            filename,
            published,
            frames,
            seed=copy.model.seed,
            attempt=claim.attempt,
        )
        uniq.mark_journaled(connection, claim, self._clock())
        logger.bind(file=filename, profile=profile, copy_index=claim.copy_index).info(
            "Копия uniq опубликована и ждёт QC"
        )
        return _artifact(
            filename,
            profile,
            published,
            _qc_pending_meta(claim, copy, published_result, frames),
        )

    def _source_failure(
        self,
        connection: Any,
        claim: uniq.UniqClaim,
        profile: str,
        filename: str,
        source_dir: Path,
        error: UniqSourceError,
    ) -> Artifact:
        """Close the claim of an unusable source and retry the item."""
        uniq.invalidate_claim(connection, claim, error=str(error), now=self._clock())
        logger.bind(file=filename, profile=profile, error=error).warning(
            "Uniq отменил копию источника: {}", error
        )
        return _artifact(
            filename,
            profile,
            source_dir,
            _meta("retry", error=str(error), source=claim.source_path),
        )

    def _permanent_failure(
        self,
        connection: Any,
        claim: uniq.UniqClaim,
        profile: str,
        filename: str,
        source_dir: Path,
        error: UniqPermanentError,
    ) -> Artifact:
        """Close the claim of a rejected job and fail the item."""
        uniq.fail_claim(connection, claim, error=str(error), now=self._clock())
        logger.bind(file=filename, profile=profile, error=error).error("Uniq отклонил задание")
        return _artifact(
            filename,
            profile,
            source_dir,
            _meta("failed", error=str(error), source=claim.source_path),
        )

    def _retry_failure(
        self,
        connection: Any,
        claim: uniq.UniqClaim,
        profile: str,
        filename: str,
        source_dir: Path,
        error: Exception,
        message: str,
    ) -> Artifact:
        """Release the claim after a transient failure and retry the item."""
        uniq.release_claim(connection, claim, error=str(error), now=self._clock())
        logger.bind(
            file=filename,
            profile=profile,
            error=error,
            error_type=type(error).__name__,
        ).warning("{}: {}", message, error)
        return _artifact(
            filename,
            profile,
            source_dir,
            _meta("retry", error=str(error), source=claim.source_path),
        )

    def _copy(
        self,
        connection: Any,
        context: PipelineContext,
        claim: uniq.UniqClaim,
        language: str,
        profile: str,
        source_dir: Path,
        now: datetime,
    ) -> RenderedCopy:
        """Adopt a valid previous output or render a new attempt."""
        adopted = _valid_copy(claim)
        if adopted is not None:
            return adopted
        if claim.status == uniq.COMPLETED:
            raise UniqSourceError("завершённая копия uniq потеряла output")
        source = _source_file(context.data_dir, language, profile, claim.source_path)
        if source is None or not source.is_file():
            mark_missing(connection, [claim.source_path], _stamp(now))
            connection.commit()
            raise UniqSourceError("источник uniq пропал с диска")
        row = get_source(connection, claim.source_path)
        if row is None or row.sha256 != claim.source_sha256:
            raise UniqSourceError("sha256 источника uniq изменился")
        if row.use_count < claim.copy_index - 1:
            raise UniqSourceError("use_count источника uniq уже изменился")
        try:
            digest = sha256_file(source)
        except OSError as ex:
            raise UniqSourceError(f"источник uniq не читается: {ex}") from ex
        if digest != claim.source_sha256:
            raise UniqSourceError("sha256 файла источника uniq изменился")
        attempt_dir = Path(claim.attempt_dir or source_dir / ".attempt").resolve()
        _discard_attempt(attempt_dir)
        attempt_dir.mkdir(parents=True, exist_ok=True)
        output = attempt_dir / _OUTPUT_NAME
        result = attempt_dir / _RESULT_NAME
        settings = context.settings
        process = run_engine(
            settings.uniq_executable,
            input_path=source,
            output_path=output,
            result_path=result,
            engine_profile=_engine_profile(context, profile),
            copy_index=claim.copy_index,
            attempt=claim.attempt,
            timeout=settings.uniq_timeout,
            cwd=_engine_cwd(settings, attempt_dir),
        )
        if process.returncode != 0:
            _raise_process_failure(result, process)
        model, raw = read_result(result)
        digest, size = validate_completed(model, output)
        return RenderedCopy(output, result, model, raw, digest, size)

    def _commit(
        self,
        connection: Any,
        context: PipelineContext,
        claim: uniq.UniqClaim,
        published: Path,
        published_result: Path,
        copy: RenderedCopy,
        now: datetime,
    ) -> bool:
        """Commit a rendered copy, or verify an already completed claim."""
        if claim.status == uniq.COMPLETED:
            # A crash between the claim commit and the journal leaves a
            # completed claim without a QC row; create only the missing row so
            # an existing pass is never reset.
            uniq_qc.ensure_pending(
                connection,
                profile_id=claim.profile_id,
                source_path=claim.source_path,
                copy_index=claim.copy_index,
                result_json=claim.result_json,
                output_sha256=claim.output_sha256,
                now=now,
            )
            connection.commit()
            return True
        return uniq.complete_claim(
            connection,
            claim,
            output_sha256=copy.sha256,
            result_json=copy.raw_result.decode("utf-8", errors="replace"),
            published_path=published,
            published_result_path=published_result,
            now=now,
            lease_seconds=context.settings.uniq_lease_seconds,
        )


def _rendered_frames(copy: RenderedCopy) -> int:
    """Measure the frame count of a rendered copy before it is published.

    The engine result does not promise media metadata, and the assembly step
    refuses an item without a frame count. CF probes the MP4 itself instead of
    trusting a number from the result document.

    Raises:
        UniqRetryableError: ``ffprobe`` is missing, the file is unreadable or
            the probe reports no frame count; a later tick retries the item.
    """
    info = probe_media(copy.output)
    if info is None or info.frames is None:
        raise UniqRetryableError(f"не удалось измерить число кадров копии uniq: {copy.output.name}")
    return info.frames


def _publish_copy(
    copy: RenderedCopy,
    source_dir: Path,
    filename: str,
) -> tuple[Path, Path]:
    """Atomically publish a validated copy and its result sidecar."""
    source_dir.mkdir(parents=True, exist_ok=True)
    output = source_dir / filename
    result = source_dir / f"{filename}{_RESULT_SUFFIX}"
    if output.is_file() and result.is_file() and _matches(output, result, copy.sha256):
        return output, result
    _quarantine(output)
    _quarantine(result)
    temporary_output = source_dir / f".{filename}.{uuid.uuid4().hex}.tmp"
    temporary_result = source_dir / f".{filename}.{uuid.uuid4().hex}.json.tmp"
    try:
        shutil.copyfile(copy.output, temporary_output)
        temporary_result.write_bytes(copy.raw_result)
        temporary_output.replace(output)
        temporary_result.replace(result)
    except OSError:
        temporary_output.unlink(missing_ok=True)
        temporary_result.unlink(missing_ok=True)
        raise
    return output, result


def _plan_layer(layer: Layer, context: PipelineContext) -> tuple[Artifact, ...]:
    """Plan item names of one uniq layer without touching the cursor."""
    del layer
    return _plan_items(context)


def _plan_items(context: PipelineContext) -> tuple[Artifact, ...]:
    """Plan item names of every profile without touching the cursor."""
    artifacts: list[Artifact] = []
    for profile in context.profiles:
        info = _profile_info(profile, context)
        run_dir = context_run_dir(context, info.language, profile_slug(profile))
        for seq in range(1, context.count + 1):
            filename = _item_name(profile_slug(profile), context.run_id, seq)
            artifacts.append(
                Artifact(
                    item=filename,
                    profile=profile.name,
                    kind=ArtifactKind.VIDEO,
                    path=run_dir / _SOURCE_DIR / filename,
                    media_type=_MEDIA_TYPE,
                    meta=_meta("planned"),
                )
            )
    return tuple(artifacts)


def _render_copy(
    settings: Any,
    source: Path,
    output: Path,
    result: Path,
    profile: str,
    copy_index: int,
    *,
    attempt: int,
    attempt_dir: Path,
    engine_profile: str,
) -> RenderedCopy:
    """Run the engine on *source* and validate the rendered output.

    ``profile`` is the CF profile that owns the source; ``engine_profile`` is
    its external uniq profile and the only value passed as ``--profile``.
    There is no fallback: a caller without an ``engine_profile`` must fail
    before the render.

    The engine runs with ``cwd`` set to the attempt directory, so every path
    passed on its command line is resolved first: a relative shadow root must
    not turn ``--output`` and ``--result`` into paths relative to that cwd.
    """
    if not engine_profile.strip():
        raise UniqPermanentError(f"у uniq-профиля {profile} нет engine_profile")
    source = source.resolve()
    output = output.resolve()
    result = result.resolve()
    process = run_engine(
        settings.uniq_executable,
        input_path=source,
        output_path=output,
        result_path=result,
        engine_profile=engine_profile,
        copy_index=copy_index,
        attempt=attempt,
        timeout=settings.uniq_timeout,
        cwd=_engine_cwd(settings, attempt_dir),
    )
    if process.returncode != 0:
        _raise_process_failure(result, process)
    model, raw = read_result(result)
    digest, size = validate_completed(model, output)
    return RenderedCopy(output, result, model, raw, digest, size)


def _valid_copy(claim: uniq.UniqClaim) -> RenderedCopy | None:
    """Return the first valid output/result pair of a claim, if any."""
    outputs = _existing_paths(
        claim.published_path,
        _attempt_path(claim.attempt_dir, _OUTPUT_NAME),
        _attempt_path(claim.previous_attempt_dir, _OUTPUT_NAME),
    )
    results = _existing_paths(
        claim.published_result_path,
        _attempt_path(claim.attempt_dir, _RESULT_NAME),
        _attempt_path(claim.previous_attempt_dir, _RESULT_NAME),
    )
    for output in outputs:
        for result in results:
            try:
                model, raw = read_result(result)
                if model.status is not UniqStatus.COMPLETED:
                    continue
                digest, size = validate_completed(model, output)
            except (UniqPermanentError, UniqRetryableError, OSError) as ex:
                logger.bind(
                    path=str(result),
                    error=ex,
                    error_type=type(ex).__name__,
                ).debug("Кандидат uniq не прошёл проверку: {}", ex)
                continue
            return RenderedCopy(output, result, model, raw, digest, size)
    return None


def _existing_paths(*values: str | None) -> tuple[Path, ...]:
    """Return unique existing files of the candidate paths."""
    paths: dict[Path, None] = {}
    for value in values:
        if value is None:
            continue
        path = Path(value)
        if path.is_file():
            paths[path] = None
    return tuple(paths)


def _attempt_path(directory: str | None, name: str) -> str | None:
    """Return a path inside an attempt directory, if the directory is known."""
    return None if directory is None else str(Path(directory) / name)


def _raise_process_failure(result: Path, process: Any) -> None:
    """Raise the permanent or retryable failure of a non-zero engine exit."""
    if result.is_file():
        try:
            model, _raw = read_result(result)
        except UniqPermanentError:
            raise
        except UniqRetryableError as ex:
            logger.bind(
                path=str(result),
                error=ex,
                error_type=type(ex).__name__,
            ).debug("Результат uniq не читается, движок мог не завершить render: {}", ex)
        else:
            if model.status is not UniqStatus.COMPLETED:
                raise classify_status(model)
    raise UniqRetryableError(failure_text(process))


def claim_source_path(data_dir: Path, claim: uniq.UniqClaim) -> Path | None:
    """Resolve the profile source of a uniq claim inside its own folder.

    The QC step re-checks the source identity through this path so it applies
    the same containment rule as the producer.
    """
    return _source_file(data_dir, claim.language, claim.profile_id, claim.source_path)


def _source_file(data_dir: Path, language: str, profile: str, stored: str) -> Path | None:
    """Resolve a stored source inside its profile folder, or return ``None``."""
    if not is_source_path(stored):
        return None
    root = (data_dir / SOURCES_DIR / language / profile.replace("/", "_")).resolve()
    candidate = (data_dir / stored).resolve()
    data_root = data_dir.resolve()
    if not candidate.is_relative_to(root) or not candidate.is_relative_to(data_root):
        return None
    return candidate


def _profile_info(profile: Any, context: PipelineContext) -> Any:
    """Return the registry entry of a profile or raise a permanent error."""
    from content_factory.services.profiles import get_profile

    name = str(getattr(profile, "name", "")).strip()
    if not name:
        raise UniqPermanentError("неизвестный profile uniq: пустое имя")
    try:
        info = get_profile(context.data_dir, name)
    except ProfileError as ex:
        raise UniqPermanentError(str(ex)) from ex
    if (
        info.profile_type is not ProfileType.SHORTS
        or info.method is not ProductionMethod.UNIQUEIZATION
        or PipelineBlock.UNIQ not in info.pipeline
    ):
        raise UniqPermanentError(
            f"профиль {name} не участвует в уникализации: "
            f"{info.profile_type.value}/{info.method.value}"
        )
    return info


def _engine_profile(context: PipelineContext, name: str) -> str:
    """Return the external engine profile of a uniq profile."""
    from content_factory.services.profiles import get_profile

    try:
        info = get_profile(context.data_dir, name)
        data = read_yaml_mapping(info.dir / "profile.yaml", "profile.yaml")
        return read_profile_engine_profile(data, name)
    except (ProfileError, ValueError) as ex:
        raise UniqPermanentError(f"у uniq-профиля {name} нет engine_profile") from ex


def _planned_names(
    planned: tuple[Artifact, ...] | None,
    profile: str,
    run_dir: Path,
    context: PipelineContext,
) -> list[str]:
    """Return the planned item names of one profile in their original order."""
    if planned is not None:
        own = [artifact.item for artifact in planned if artifact.profile == profile]
        if own:
            return own
    slug = run_dir.parent.name
    return [_item_name(slug, context.run_id, seq) for seq in range(1, context.count + 1)]


def _attempt_root(context: PipelineContext, run_dir: Path, filename: str) -> Path:
    """Return the attempt root of one item from settings or the run directory."""
    base = context.settings.uniq_work_dir or run_dir / "uniq"
    return Path(base) / "attempts" / filename


def _engine_cwd(settings: Any, attempt_dir: Path) -> Path:
    """Return the configured engine working directory or the attempt itself."""
    return Path(settings.uniq_cwd) if settings.uniq_cwd is not None else attempt_dir


def _item_name(slug: str, run_id: str, seq: int) -> str:
    """Return the deterministic published name of one uniq item."""
    return f"{slug}_{run_id}_{seq:03d}_uniq.mp4"


def _journal(
    context: PipelineContext,
    profile: str,
    filename: str,
    source: Path,
    frames: int,
    *,
    seed: int | None = None,
    attempt: int | None = None,
) -> None:
    """Journal a valid published source and its measured frame count.

    The item stops at ``qc_pending``: the independent QC step owns the
    transition to ``downloaded`` or ``text_ready``. The uniq producer never
    writes the old ``downloaded`` status.
    """
    if context.journal is not None:
        context.journal.qc_pending(
            context.run_id,
            profile,
            filename,
            str(source),
            frames,
            seed=seed,
            attempt=attempt,
        )


def _meta(status: str, *, error: str | None = None, source: str | None = None) -> dict[str, object]:
    """Describe a planned, retryable or failed uniq artifact."""
    return {
        "look_id": None,
        "seed": None,
        "frames": None,
        "status": status,
        "error": error,
        "source": source,
    }


def _qc_pending_meta(
    claim: uniq.UniqClaim,
    copy: RenderedCopy,
    published_result: Path,
    frames: int,
) -> dict[str, object]:
    """Describe a valid published copy that still waits for the QC gate."""
    return {
        "look_id": None,
        "seed": copy.model.seed,
        "frames": frames,
        "status": "qc_pending",
        "error": None,
        "source": claim.source_path,
        "copy_index": claim.copy_index,
        "attempt": claim.attempt,
        "engine_version": copy.model.engine_version,
        "recipe_version": copy.model.recipe_version,
        "output_sha256": copy.sha256,
        "result": str(published_result),
        "bytes": copy.size,
    }


def _artifact(filename: str, profile: str, path: Path, meta: dict[str, object]) -> Artifact:
    """Build one uniq artifact."""
    return Artifact(
        item=filename,
        profile=profile,
        kind=ArtifactKind.VIDEO,
        path=path,
        media_type=_MEDIA_TYPE,
        meta=meta,
    )


def _matches(output: Path, result: Path, sha256: str) -> bool:
    """Return whether an existing output matches the validated hash."""
    try:
        model, _raw = read_result(result)
        digest, _size = validate_completed(model, output)
    except (UniqPermanentError, UniqRetryableError, OSError):
        return False
    return model.status is UniqStatus.COMPLETED and digest == sha256


def _quarantine(path: Path) -> None:
    """Move an invalid target out of the ready path without overwriting it."""
    if not path.exists():
        return
    target = path.parent / _QUARANTINE_DIR / f"{path.name}.{datetime.now(UTC):%Y%m%dT%H%M%S%f}"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.replace(target)
    except OSError as ex:
        logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось убрать битый файл uniq {}", path
        )


def _discard_attempt(path: Path) -> None:
    """Remove leftover files of an interrupted attempt directory."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except OSError as ex:
        logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось очистить каталог попытки uniq {}", path
        )


def _owner() -> str:
    """Return a process-local claim owner identifier."""
    return f"{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _utcnow() -> datetime:
    """Return the current aware UTC time of a claim transition."""
    return datetime.now(UTC)


def _stamp(value: datetime) -> str:
    """Return an aware datetime as an ISO 8601 UTC string."""
    return value.astimezone(UTC).isoformat()


__all__ = ["UniqProducer", "claim_source_path"]
