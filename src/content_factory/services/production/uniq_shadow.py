"""Shadow uniq producer: render real sources without touching the canary.

The manual shadow run evaluates the engine on profile sources, but it must
leave the automatic canary untouched. It renders into its own run directory
and never commits a claim, ``use_count`` or cursor. Output and result stay
under the shadow root; nothing reaches stock, the legacy ``unique`` buffer or
the run journal.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from loguru import logger

from content_factory.constants import DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.sources import list_sources
from content_factory.exceptions.generator import (
    UniqPermanentError,
    UniqRetryableError,
)
from content_factory.schemas.generator.pipeline import (
    Artifact,
    ArtifactKind,
    Layer,
    PipelineContext,
)
from content_factory.schemas.generator.uniq import RenderedCopy
from content_factory.services.production.paths import context_run_dir
from content_factory.services.production.uniq import (
    _OUTPUT_NAME,
    _RESULT_NAME,
    _SOURCE_DIR,
    _artifact,
    _attempt_root,
    _discard_attempt,
    _engine_profile,
    _meta,
    _plan_layer,
    _planned_names,
    _profile_info,
    _publish_copy,
    _render_copy,
    _source_file,
)
from content_factory.utils.run_id import profile_slug

_Sources = tuple[tuple[str, Path, int], ...]


class UniqShadowProducer:
    """Render shadow copies without claims, cursor moves or a journal."""

    supported_outputs = frozenset({ArtifactKind.VIDEO})

    def plan_layer(self, layer: Layer, context: PipelineContext) -> tuple[Artifact, ...]:
        """Plan shadow item names without creating any directory."""
        return _plan_layer(layer, context)

    def produce_layer(
        self,
        layer: Layer,
        inputs: tuple[Artifact, ...],
        context: PipelineContext,
    ) -> tuple[Artifact, ...]:
        """Render one shadow copy per planned item without touching the queue."""
        del inputs
        planned = context.planned.get(layer.name)
        artifacts: list[Artifact] = []
        connection = connect(context.data_dir / DB_DIR / DB_FILENAME)
        try:
            for profile in context.profiles:
                info = _profile_info(profile, context)
                run_dir = context_run_dir(context, info.language, profile_slug(profile))
                names = _planned_names(planned, profile.name, run_dir, context)
                available = _shadow_sources(connection, context, info.language, profile.name)
                for seq, filename in enumerate(names, start=1):
                    artifacts.append(
                        _shadow_item(
                            context,
                            profile.name,
                            filename,
                            run_dir,
                            available,
                            seq,
                        )
                    )
        finally:
            connection.close()
        return tuple(artifacts)


def _shadow_item(
    context: PipelineContext,
    profile: str,
    filename: str,
    run_dir: Path,
    available: _Sources,
    seq: int,
) -> Artifact:
    """Render and publish one shadow item, or describe why it waits."""
    source_dir = run_dir / _SOURCE_DIR
    if not available:
        return _artifact(
            filename,
            profile,
            source_dir,
            _meta("retry", error="нет доступных источников uniq"),
        )
    source, path, copy_index = _shadow_choice(available, seq)
    attempt_dir = (_attempt_root(context, run_dir, filename) / "attempt-1").resolve()
    try:
        return _published_shadow(
            context,
            profile,
            filename,
            source_dir,
            source,
            path,
            copy_index,
            attempt_dir,
        )
    except UniqPermanentError as ex:
        logger.bind(file=filename, profile=profile, error=ex).error("Shadow uniq отклонён")
        return _shadow_failure(filename, profile, source_dir, source, "failed", ex)
    except (UniqRetryableError, OSError, ValueError) as ex:
        logger.bind(
            file=filename,
            profile=profile,
            error=ex,
            error_type=type(ex).__name__,
        ).warning("Shadow uniq повторит попытку: {}", ex)
        return _shadow_failure(filename, profile, source_dir, source, "retry", ex)


def _published_shadow(
    context: PipelineContext,
    profile: str,
    filename: str,
    source_dir: Path,
    source: str,
    path: Path,
    copy_index: int,
    attempt_dir: Path,
) -> Artifact:
    """Render one shadow attempt and return its published artifact."""
    _discard_attempt(attempt_dir)
    attempt_dir.mkdir(parents=True, exist_ok=True)
    copy = _render_copy(
        context.settings,
        path,
        attempt_dir / _OUTPUT_NAME,
        attempt_dir / _RESULT_NAME,
        profile,
        copy_index,
        attempt=1,
        attempt_dir=attempt_dir,
        engine_profile=_engine_profile(context, profile),
    )
    published, published_result = _publish_copy(copy, source_dir, filename)
    return _artifact(
        filename,
        profile,
        published,
        {
            **_downloaded_meta_from_copy(copy, source, copy_index),
            "result": str(published_result),
        },
    )


def _shadow_failure(
    filename: str,
    profile: str,
    source_dir: Path,
    source: str,
    status: str,
    error: Exception,
) -> Artifact:
    """Describe a shadow item that waits for the next manual run."""
    return _artifact(
        filename,
        profile,
        source_dir,
        _meta(status, error=str(error), source=source),
    )


def _shadow_choice(available: _Sources, seq: int) -> tuple[str, Path, int]:
    """Return the source and copy index of one shadow item."""
    source, path, use_count = available[(seq - 1) % len(available)]
    copy_index = use_count + (seq - 1) // len(available) + 1
    return source, path, copy_index


def _shadow_sources(
    connection: Any,
    context: PipelineContext,
    language: str,
    profile: str,
) -> _Sources:
    """Return existing profile sources as ``(stored, path, use_count)``."""
    sources: list[tuple[str, Path, int]] = []
    for item in list_sources(connection, language, profile):
        if item.missing_at is not None:
            continue
        path = _source_file(context.data_dir, language, profile, item.path)
        if path is not None and path.is_file():
            sources.append((item.path, path, item.use_count))
    return tuple(sources)


def _downloaded_meta_from_copy(
    copy: RenderedCopy,
    source: str,
    copy_index: int,
) -> dict[str, object]:
    """Describe a valid shadow copy without claiming it."""
    return {
        "look_id": None,
        "seed": copy.model.seed,
        "frames": None,
        "status": "downloaded",
        "error": None,
        "source": source,
        "copy_index": copy_index,
        "attempt": 1,
        "engine_version": copy.model.engine_version,
        "recipe_version": copy.model.recipe_version,
        "output_sha256": copy.sha256,
        "bytes": copy.size,
    }


__all__ = ["UniqShadowProducer"]
