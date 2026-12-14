"""One-shot backfill of the profile registry from existing YAML profiles.

The migration creates empty tables. This module fills them from what the
runtime already has:

* enabled languages of the legacy ``RuntimeSettings.languages`` block become
  rows of ``languages`` with their ``stock_target``; a disabled language is
  not added, so the General refill behaves exactly as before;
* every ``profiles/<category>/<name>/profile.yaml`` is indexed through the
  same writer the API creation and the profile split use.

The theme comes only from the explicit ``theme``/``niche`` field of the YAML;
the category or the directory of a profile is never used as a fallback. The
backfill is idempotent: a second run keeps existing language targets and only
refreshes profile rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from content_factory.config.runtime import load_runtime_config
from content_factory.constants import DB_DIR, DB_FILENAME, PROFILES_DIR, language_label
from content_factory.db.connection import connect
from content_factory.db.profiles import insert_language
from content_factory.exceptions.generator import ProfileError
from content_factory.schemas.profiles.registry import LanguageEntry
from content_factory.services.profiles.registry import index_profile
from content_factory.services.settings.document import settings_path


@dataclass(frozen=True, slots=True)
class BackfillSkip:
    """One profile that stayed out of the registry and the reason why."""

    profile_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class BackfillResult:
    """What one backfill run changed or refused to index."""

    indexed: tuple[str, ...]
    skipped: tuple[BackfillSkip, ...]
    added_languages: tuple[str, ...]

    @property
    def changed(self) -> bool:
        """Return whether the run wrote at least one row."""
        return bool(self.indexed or self.added_languages)


def backfill_registry(data_dir: Path) -> BackfillResult:
    """Fill the profile registry and the language catalog from the runtime.

    Args:
        data_dir: Root of the runtime data directory, usually ``app_data``.

    Returns:
        Indexed profile ids, skipped profiles with their reasons, and the
        languages added to the catalog.
    """
    added_languages = _backfill_languages(data_dir)
    indexed: list[str] = []
    skipped: list[BackfillSkip] = []
    for profile_id in _yaml_profile_ids(data_dir):
        try:
            index_profile(data_dir, profile_id)
        except ProfileError as ex:
            skipped.append(BackfillSkip(profile_id=profile_id, reason=str(ex)))
        else:
            indexed.append(profile_id)
    return BackfillResult(
        indexed=tuple(indexed),
        skipped=tuple(skipped),
        added_languages=added_languages,
    )


def _backfill_languages(data_dir: Path) -> tuple[str, ...]:
    """Copy enabled legacy languages into the catalog without overwriting."""
    runtime = load_runtime_config(settings_path(data_dir), seed=False)
    added: list[str] = []
    connection = connect(data_dir / DB_DIR / DB_FILENAME)
    try:
        for code, config in sorted(runtime.languages.items()):
            if not config.enabled:
                continue
            if insert_language(
                connection,
                LanguageEntry(
                    code=code,
                    title=language_label(code),
                    stock_target=config.stock_target,
                ),
            ):
                added.append(code)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
    return tuple(added)


def _yaml_profile_ids(data_dir: Path) -> tuple[str, ...]:
    """Return every ``category/name`` profile id found under ``profiles``."""
    root = data_dir / PROFILES_DIR
    if not root.is_dir():
        return ()
    ids: list[str] = []
    for path in sorted(root.rglob("profile.yaml")):
        relative = path.relative_to(root)
        parts = relative.parts
        if len(parts) != 3 or parts[0] == "_shared":
            continue
        ids.append(f"{parts[0]}/{parts[1]}")
    return tuple(ids)


__all__ = ["BackfillResult", "BackfillSkip", "backfill_registry"]
