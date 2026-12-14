"""One title assignment pass over the stock."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from loguru import logger

from content_factory.config.settings import TitlesSettings
from content_factory.constants import CONTENT_DIR, DB_DIR, DB_FILENAME
from content_factory.db.connection import connect
from content_factory.db.errors import DatabaseError
from content_factory.db.titles import (
    clear_failure,
    load_titles,
    prune_failures,
    recent_titles,
    record_failure,
    save_title,
)
from content_factory.db.video_meta import load_video_meta
from content_factory.exceptions.titles import TitleError
from content_factory.schemas.content.titles import TitlePassResult
from content_factory.schemas.content.video import VideoMeta
from content_factory.schemas.database.port import Connection
from content_factory.schemas.profiles.delivery import TitlePolicy
from content_factory.schemas.stock.layout import StockFile
from content_factory.services.profiles import list_profiles, title_policy
from content_factory.services.stock import stock_files
from content_factory.services.titles.client import GENERAL_TITLE_RULES, generate_titles
from content_factory.services.titles.frames import extract_frames
from content_factory.services.titles.text import (
    clean_title,
    description_title_key,
    normalize_title_key,
    validate_title,
)

_RECENT_LIMIT = 40
_EMPTY_META = VideoMeta(description="", query="")
# Three failed ten-minute ticks mean the file has been retried for half an
# hour; one alert then tells the operator instead of silent endless retries.
_STUCK_AFTER = 3


@dataclass(frozen=True, slots=True)
class _Target:
    """One untitled stock file and the prompt settings of its source."""

    item: StockFile
    model: str
    rules: str


def assign_titles(
    data_dir: Path,
    settings: TitlesSettings,
    *,
    now: datetime | None = None,
) -> TitlePassResult:
    """Generate titles for stock files that have none yet.

    Both layouts are read: the nested ``content/<niche>/<language>`` and the
    legacy flat ``content/<language>``. The language comes from the language
    directory name. A file without a row in ``downloads``/``videos`` is still
    titled from its frames, with an empty description and no duration. Files
    of a ``fixed`` or ``none`` profile need no generation and are left out of
    the candidates. A non-empty profile id missing from the registry is logged
    and skipped: an archived or broken profile never gets a General title.
    General stock without a profile uses ``TITLES_MODEL`` and
    ``GENERAL_TITLE_RULES``. Errors of one file are logged and skipped;
    database errors are not swallowed.

    Args:
        data_dir: Root of the runtime data directory.
        settings: Title API settings.
        now: Creation moment of the stored rows; defaults to UTC now.

    Returns:
        Counts of candidates, saved titles, skipped and failed files, and the
        files that reached the stuck threshold in this pass.
    """
    moment = now or datetime.now(UTC)
    db_path = data_dir / DB_DIR / DB_FILENAME
    files = stock_files(data_dir / CONTENT_DIR)
    policies = _title_policies(data_dir)
    connection = connect(db_path)
    try:
        _prune_failures(connection, {item.path.stem for item in files})
        stored = load_titles(db_path, [item.path.stem for item in files])
        targets = _targets(files, stored, policies, settings)
        meta = load_video_meta(db_path, [target.item.path.stem for target in targets])
        recent = list(recent_titles(db_path))
        titled = 0
        skipped = 0
        failed = 0
        stuck: list[str] = []
        for target in targets:
            result, recent, failures = _title_one(
                connection,
                target.item.path,
                target.item.language,
                meta.get(target.item.path.stem, _EMPTY_META),
                recent,
                settings,
                target.model,
                target.rules,
                moment,
            )
            if result is None:
                skipped += 1
                failed += 1
                if failures == _STUCK_AFTER:
                    stuck.append(str(target.item.path))
            else:
                titled += 1
    finally:
        connection.close()
    return TitlePassResult(
        candidates=len(targets),
        titled=titled,
        skipped=skipped,
        failed=failed,
        stuck=tuple(stuck),
    )


def _title_policies(data_dir: Path) -> dict[str, TitlePolicy]:
    """Return the title policy of every readable profile by its id."""
    return {profile.id: title_policy(profile.delivery.title) for profile in list_profiles(data_dir)}


def _targets(
    files: Sequence[StockFile],
    stored: Mapping[str, str],
    policies: Mapping[str, TitlePolicy],
    settings: TitlesSettings,
) -> list[_Target]:
    """Return untitled files that need a title and their prompt settings.

    General stock has no profile id and uses the global model and rules. A
    profile keeps its own generated settings; ``fixed`` and ``none`` profiles
    are skipped. An unknown non-empty profile id is reported once and skipped
    instead of inheriting the General configuration.
    """
    unknown = sorted(
        {
            item.profile_id
            for item in files
            if item.profile_id is not None
            and item.path.stem not in stored
            and item.profile_id not in policies
        }
    )
    for profile_id in unknown:
        logger.bind(profile_id=profile_id).warning(
            "Профиль {} не найден: названия его стока не генерируются",
            profile_id,
        )
    targets: list[_Target] = []
    for item in files:
        if item.path.stem in stored:
            continue
        config = _generation_config(item.profile_id, policies, settings)
        if config is None:
            continue
        model, rules = config
        targets.append(_Target(item, model, rules))
    return targets


def _generation_config(
    profile_id: str | None,
    policies: Mapping[str, TitlePolicy],
    settings: TitlesSettings,
) -> tuple[str, str] | None:
    """Return the model and rules for one file, or ``None`` to skip it."""
    if profile_id is None:
        return settings.model, GENERAL_TITLE_RULES
    policy = policies.get(profile_id)
    if policy is None or not policy.needs_generation:
        return None
    if policy.model is None or policy.rules is None:
        logger.bind(profile_id=profile_id).warning(
            "Профиль {} не задал model и rules названий: генерация пропущена",
            profile_id,
        )
        return None
    return policy.model, policy.rules


def _title_one(
    connection: Connection,
    path: Path,
    language: str,
    meta: VideoMeta,
    recent: list[str],
    settings: TitlesSettings,
    model: str,
    rules: str,
    moment: datetime,
) -> tuple[str | None, list[str], int]:
    """Title one stock file, returning the title, the recent list and failures."""
    try:
        frames = extract_frames(path, meta.duration)
        if not frames:
            logger.bind(path=str(path)).warning("Не удалось получить ни одного кадра")
            return None, recent, _note_failure(connection, path.stem, "нет кадров", moment)
        options = generate_titles(
            frames,
            language,
            meta.description,
            meta.query,
            recent,
            settings,
            model=model,
            rules=rules,
        )
    except (TitleError, OSError) as ex:
        logger.bind(path=str(path), error=ex, error_type=type(ex).__name__).warning(
            "Не удалось подготовить название"
        )
        return (
            None,
            recent,
            _note_failure(connection, path.stem, f"{type(ex).__name__}: {ex}", moment),
        )
    saved = _save_candidate(
        connection,
        path.stem,
        options,
        language,
        moment,
        description_title_key(meta.description),
    )
    if saved is None:
        logger.bind(path=str(path)).warning("Все варианты названия заняты или невалидны")
        return (
            None,
            recent,
            _note_failure(connection, path.stem, "все варианты названия заняты", moment),
        )
    _forget_failure(connection, path.stem)
    return saved, ([saved, *recent])[:_RECENT_LIMIT], 0


def _prune_failures(connection: Connection, existing: set[str]) -> None:
    """Drop streaks of missing files, keeping the title pass alive on a DB error."""
    try:
        prune_failures(connection, existing)
    except DatabaseError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось очистить счётчики неудач названий"
        )
        _rollback(connection)


def _note_failure(connection: Connection, sha256: str, error: str, moment: datetime) -> int:
    """Record one failed pass, returning zero when the counter cannot be written."""
    try:
        return record_failure(connection, sha256, error, now=moment)
    except DatabaseError as ex:
        logger.bind(sha256=sha256, error=ex, error_type=type(ex).__name__).warning(
            "Не удалось записать счётчик неудач названия"
        )
        _rollback(connection)
        return 0


def _forget_failure(connection: Connection, sha256: str) -> None:
    """Clear the failure streak after a title was saved, best effort."""
    try:
        clear_failure(connection, sha256)
    except DatabaseError as ex:
        logger.bind(sha256=sha256, error=ex, error_type=type(ex).__name__).warning(
            "Не удалось сбросить счётчик неудач названия"
        )
        _rollback(connection)


def _rollback(connection: Connection) -> None:
    """Return an aborted PostgreSQL transaction to a usable state.

    A failed statement leaves ``autocommit=False`` connections unusable until
    the transaction is rolled back; without this the next title write would
    fail and the whole pass would stop.
    """
    try:
        connection.rollback()
    except DatabaseError as ex:
        logger.bind(error=ex, error_type=type(ex).__name__).warning(
            "Не удалось откатить прерванную транзакцию"
        )


def _save_candidate(
    connection: Connection,
    sha256: str,
    options: tuple[str, ...],
    language: str,
    moment: datetime,
    description_key: str,
) -> str | None:
    """Store the first free and valid option, or return ``None``."""
    for option in options:
        title = clean_title(option)
        if not validate_title(title, language):
            continue
        try:
            norm = normalize_title_key(title)
        except ValueError as ex:
            logger.bind(sha256=sha256, error_type=type(ex).__name__).debug(
                "Вариант названия без букв и цифр пропущен: {}",
                sha256[:8],
            )
            continue
        if description_key and norm == description_key:
            continue
        if save_title(connection, sha256, title, norm, moment.isoformat()):
            return title
    return None
