"""Storage of profile prompts, checks, topics, titles and text settings.

The profile files stay on disk as assets and backups, while the operational
text data lives in the database:

* prompt cards with an append-only version history;
* declarative checks with JSON criteria, floors, thresholds and params;
* the anti-repeat topic pool and the already used titles;
* per-profile writer settings and recency windows.

The module is driver-agnostic: statements use the shared ``?`` placeholders,
JSON columns are stored as text and parsed back on read, and the topic pick
uses a write transaction on SQLite and ``SELECT ... FOR UPDATE`` on
PostgreSQL so two ticks never pick the same topic at once.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from content_factory.schemas.profiles.checks import ProfileCheck

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection, Row

_REASONING_EFFORTS = frozenset({"none", "low", "high", "max"})
_DEFAULT_WINDOW = 50
_PUNCTUATION_SPACE = re.compile(r"[^\w\s]", re.UNICODE)
_SPACES = re.compile(r"\s+", re.UNICODE)


_MISSING = object()


def _row_get(record: object, key: str, default: object = _MISSING) -> Any:
    """Read one record field by name as a database row does."""
    try:
        return getattr(record, key)
    except AttributeError:
        if default is _MISSING:
            raise KeyError(key) from None
        return default


@dataclass(frozen=True, slots=True)
class PromptRecord:
    """One prompt card of a profile."""

    id: int
    profile_id: str
    role: str
    card_id: str
    title: str
    description: str
    body: str
    position: int
    enabled: bool
    created_at: str
    updated_at: str

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


@dataclass(frozen=True, slots=True)
class PromptVersionRecord:
    """One append-only version of a prompt card."""

    id: int
    prompt_id: int
    version: int
    title: str
    description: str
    body: str
    created_at: str

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


@dataclass(frozen=True, slots=True)
class CheckRecord:
    """One declarative profile check as stored in the database."""

    profile_id: str
    check_id: str
    kind: str
    stage: str
    enabled: bool
    position: int
    name: str | None
    description: str | None
    model: str | None
    reasoning_effort: str | None
    prompt: str | None
    criteria: tuple[str, ...]
    floors: dict[str, int]
    pass_score: int | None
    thresholds: dict[str, float]
    params: dict[str, object]
    artifact: str | None
    frames: int | None
    attempts: int | None
    timeout_seconds: float | None
    created_at: str
    updated_at: str

    @property
    def id(self) -> str:
        """Return the check identifier under the ``ProfileCheck`` name."""
        return self.check_id

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


@dataclass(frozen=True, slots=True)
class TopicRecord:
    """One topic of the anti-repeat pool of a profile."""

    id: int
    profile_id: str
    text: str
    active: bool
    last_used_at: str | None
    use_count: int
    created_at: str
    updated_at: str

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


@dataclass(frozen=True, slots=True)
class TextSettings:
    """Writer model and recency windows of a profile."""

    profile_id: str
    writer_model: str | None
    writer_reasoning_effort: str | None
    topic_window: int
    title_window: int
    updated_at: str | None

    def __getitem__(self, key: str) -> Any:
        """Return one field by name, as a database row does."""
        return _row_get(self, key)

    def get(self, key: str, default: object = None) -> Any:
        """Return one field by name or *default* when it is absent."""
        return _row_get(self, key, default)


_PROMPT_COLUMNS = (
    "id, profile_id, role, card_id, title, description, body, position, "
    "enabled, created_at, updated_at"
)
_INSERT_PROMPT = """
INSERT INTO profile_prompts (
    profile_id, role, card_id, title, description, body, position,
    enabled, created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
RETURNING id
"""
_UPDATE_PROMPT = """
UPDATE profile_prompts
SET title = ?, description = ?, body = ?, position = ?, enabled = ?, updated_at = ?
WHERE id = ?
"""
_UPDATE_PROMPT_META = """
UPDATE profile_prompts
SET position = ?, enabled = ?, updated_at = ?
WHERE id = ?
"""
_INSERT_PROMPT_VERSION = """
INSERT INTO profile_prompt_versions (
    prompt_id, version, title, description, body, created_at
) VALUES (?, ?, ?, ?, ?, ?)
"""
_NEXT_PROMPT_VERSION = """
SELECT COALESCE(MAX(version), 0) + 1 AS next_version
FROM profile_prompt_versions
WHERE prompt_id = ?
"""

_CHECK_COLUMNS = (
    "profile_id, check_id, kind, stage, enabled, position, name, description, "
    "model, reasoning_effort, prompt, criteria, floors, pass_score, thresholds, "
    "params, artifact, frames, attempts, timeout_seconds, created_at, updated_at"
)
_UPSERT_CHECK = """
INSERT INTO profile_checks (
    profile_id, check_id, kind, stage, enabled, position, name, description,
    model, reasoning_effort, prompt, criteria, floors, pass_score, thresholds,
    params, artifact, frames, attempts, timeout_seconds, created_at, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(profile_id, check_id) DO UPDATE SET
    kind = excluded.kind,
    stage = excluded.stage,
    enabled = excluded.enabled,
    position = excluded.position,
    name = excluded.name,
    description = excluded.description,
    model = excluded.model,
    reasoning_effort = excluded.reasoning_effort,
    prompt = excluded.prompt,
    criteria = excluded.criteria,
    floors = excluded.floors,
    pass_score = excluded.pass_score,
    thresholds = excluded.thresholds,
    params = excluded.params,
    artifact = excluded.artifact,
    frames = excluded.frames,
    attempts = excluded.attempts,
    timeout_seconds = excluded.timeout_seconds,
    updated_at = excluded.updated_at
"""

_TOPIC_COLUMNS = "id, profile_id, text, active, last_used_at, use_count, created_at, updated_at"
_INSERT_TOPIC = """
INSERT INTO profile_topics (
    profile_id, text, active, last_used_at, use_count, created_at, updated_at
) VALUES (?, ?, ?, NULL, 0, ?, ?)
ON CONFLICT(profile_id, text) DO NOTHING
"""


def list_prompts(
    connection: Connection,
    profile_id: str,
    role: str | None = None,
    enabled_only: bool = True,
) -> list[PromptRecord]:
    """Return prompt cards of one profile ordered by position and card id."""
    clauses = ["profile_id = ?"]
    params: list[object] = [profile_id]
    if role is not None:
        clauses.append("role = ?")
        params.append(role)
    if enabled_only:
        clauses.append("enabled = 1")
    sql = (
        f"SELECT {_PROMPT_COLUMNS} FROM profile_prompts "
        f"WHERE {' AND '.join(clauses)} ORDER BY position ASC, card_id ASC, id ASC"
    )
    rows = connection.execute(sql, params).fetchall()
    return [_prompt_from_row(row) for row in rows]


def get_prompt(
    connection: Connection,
    profile_id: str,
    role: str,
    card_id: str,
) -> PromptRecord | None:
    """Return one prompt card by profile, role and card id, or ``None``."""
    row = connection.execute(
        f"SELECT {_PROMPT_COLUMNS} FROM profile_prompts "
        "WHERE profile_id = ? AND role = ? AND card_id = ?",
        (profile_id, role, card_id),
    ).fetchone()
    return None if row is None else _prompt_from_row(row)


def upsert_prompt(
    connection: Connection,
    profile_id: str,
    role: str,
    card_id: str,
    body: str,
    title: str = "",
    description: str = "",
    position: int = 0,
    enabled: bool = True,
    now: str | None = None,
) -> PromptRecord:
    """Create or update a prompt card and append a version on content change.

    A repeated call with the same ``body``, ``title`` and ``description``
    updates only the presentation fields and does not add a version.
    """
    moment = now or _now()
    connection.begin()
    try:
        _write_prompt(
            connection,
            profile_id,
            role,
            card_id,
            body,
            title=title,
            description=description,
            position=position,
            enabled=enabled,
            moment=moment,
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    prompt = get_prompt(connection, profile_id, role, card_id)
    assert prompt is not None
    return prompt


def _write_prompt(
    connection: Connection,
    profile_id: str,
    role: str,
    card_id: str,
    body: str,
    *,
    title: str,
    description: str,
    position: int,
    enabled: bool,
    moment: str,
) -> None:
    """Insert a new prompt card or update the existing one inside a transaction."""
    row = connection.execute(
        "SELECT id, title, description, body, position, enabled "
        "FROM profile_prompts WHERE profile_id = ? AND role = ? AND card_id = ?",
        (profile_id, role, card_id),
    ).fetchone()
    if row is None:
        _insert_prompt(
            connection,
            profile_id,
            role,
            card_id,
            body,
            title=title,
            description=description,
            position=position,
            enabled=enabled,
            moment=moment,
        )
        return
    _update_prompt(
        connection,
        int(row["id"]),
        row,
        title=title,
        description=description,
        body=body,
        position=position,
        enabled=enabled,
        moment=moment,
    )


def _insert_prompt(
    connection: Connection,
    profile_id: str,
    role: str,
    card_id: str,
    body: str,
    *,
    title: str,
    description: str,
    position: int,
    enabled: bool,
    moment: str,
) -> None:
    """Insert a new prompt card together with its first version."""
    inserted = connection.execute(
        _INSERT_PROMPT,
        (
            profile_id,
            role,
            card_id,
            title,
            description,
            body,
            position,
            int(enabled),
            moment,
            moment,
        ),
    ).fetchone()
    if inserted is None:
        raise RuntimeError("prompt id was not returned")
    prompt_id = int(inserted["id"])
    connection.execute(
        _INSERT_PROMPT_VERSION,
        (prompt_id, 1, title, description, body, moment),
    )


def _update_prompt(
    connection: Connection,
    prompt_id: int,
    row: Row,
    *,
    title: str,
    description: str,
    body: str,
    position: int,
    enabled: bool,
    moment: str,
) -> None:
    """Update an existing prompt card and append a version on content change."""
    changed = (
        str(row["title"]) != title
        or str(row["description"]) != description
        or str(row["body"]) != body
    )
    meta_changed = int(row["position"]) != position or bool(row["enabled"]) is not enabled
    if changed:
        connection.execute(
            _UPDATE_PROMPT,
            (title, description, body, position, int(enabled), moment, prompt_id),
        )
        version_row = connection.execute(_NEXT_PROMPT_VERSION, (prompt_id,)).fetchone()
        version = 1 if version_row is None else int(version_row["next_version"])
        connection.execute(
            _INSERT_PROMPT_VERSION,
            (prompt_id, version, title, description, body, moment),
        )
    elif meta_changed:
        connection.execute(
            _UPDATE_PROMPT_META,
            (position, int(enabled), moment, prompt_id),
        )


def list_prompt_versions(connection: Connection, prompt_id: int) -> list[PromptVersionRecord]:
    """Return the append-only version history of one prompt in version order."""
    rows = connection.execute(
        """
        SELECT id, prompt_id, version, title, description, body, created_at
        FROM profile_prompt_versions
        WHERE prompt_id = ?
        ORDER BY version ASC
        """,
        (prompt_id,),
    ).fetchall()
    return [
        PromptVersionRecord(
            id=int(row["id"]),
            prompt_id=int(row["prompt_id"]),
            version=int(row["version"]),
            title=str(row["title"]),
            description=str(row["description"]),
            body=str(row["body"]),
            created_at=str(row["created_at"]),
        )
        for row in rows
    ]


def list_checks(
    connection: Connection,
    profile_id: str,
    stage: str | None = None,
    enabled_only: bool = True,
) -> list[CheckRecord]:
    """Return checks of one profile ordered by position and check id."""
    clauses = ["profile_id = ?"]
    params: list[object] = [profile_id]
    if stage is not None:
        clauses.append("stage = ?")
        params.append(stage)
    if enabled_only:
        clauses.append("enabled = 1")
    sql = (
        f"SELECT {_CHECK_COLUMNS} FROM profile_checks "
        f"WHERE {' AND '.join(clauses)} ORDER BY position ASC, check_id ASC"
    )
    rows = connection.execute(sql, params).fetchall()
    return [_check_from_row(row) for row in rows]


def upsert_check(
    connection: Connection,
    profile_id: str,
    check: ProfileCheck | Mapping[str, Any],
    position: int | None = None,
    now: str | None = None,
) -> CheckRecord:
    """Insert or update one declarative check with JSON fields serialized."""
    normalized = _normalize_check(check)
    moment = now or _now()
    effort = normalized.reasoning_effort
    if effort is not None and effort not in _REASONING_EFFORTS:
        raise ValueError(f"недопустимый reasoning_effort: {effort!r}")
    if normalized.pass_score is not None and not 0 <= normalized.pass_score <= 100:
        raise ValueError(f"pass_score должен быть в диапазоне 0..100: {normalized.pass_score}")
    position_value = 0 if position is None else position
    if isinstance(check, Mapping):
        position_value = int(check.get("position", position_value))
    values = (
        profile_id,
        normalized.id,
        normalized.kind,
        normalized.stage,
        int(normalized.enabled),
        position_value,
        normalized.name,
        normalized.description,
        normalized.model,
        effort,
        normalized.prompt,
        _dump(list(normalized.criteria)),
        _dump(dict(normalized.floors)),
        normalized.pass_score,
        _dump(dict(normalized.thresholds)),
        _dump(dict(normalized.params)),
        normalized.artifact,
        normalized.frames,
        normalized.attempts,
        normalized.timeout_seconds,
        moment,
        moment,
    )
    connection.begin()
    try:
        connection.execute(_UPSERT_CHECK, values)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    record = _find_check(connection, profile_id, normalized.id)
    assert record is not None
    return record


def list_topics(
    connection: Connection,
    profile_id: str,
    active_only: bool = True,
) -> list[TopicRecord]:
    """Return topics of one profile in insertion order."""
    where = "profile_id = ? AND active = 1" if active_only else "profile_id = ?"
    rows = connection.execute(
        f"SELECT {_TOPIC_COLUMNS} FROM profile_topics WHERE {where} ORDER BY id ASC",
        (profile_id,),
    ).fetchall()
    return [_topic_from_row(row) for row in rows]


def add_topic(
    connection: Connection,
    profile_id: str,
    text: str,
    active: bool = True,
    now: str | None = None,
) -> bool:
    """Add one topic unless the profile already has it; return insertion fact."""
    moment = now or _now()
    connection.begin()
    try:
        cursor = connection.execute(
            _INSERT_TOPIC,
            (profile_id, text, int(active), moment, moment),
        )
        inserted = cursor.rowcount > 0
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return inserted


def upsert_topics(
    connection: Connection,
    profile_id: str,
    texts: Iterable[str],
    now: str | None = None,
) -> int:
    """Add a batch of topics idempotently, keeping their usage history."""
    moment = now or _now()
    inserted = 0
    connection.begin()
    try:
        for text in texts:
            cursor = connection.execute(
                _INSERT_TOPIC,
                (profile_id, text, 1, moment, moment),
            )
            if cursor.rowcount > 0:
                inserted += 1
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return inserted


def get_text_settings(connection: Connection, profile_id: str) -> TextSettings:
    """Return writer settings and windows, or the defaults without a row."""
    row = connection.execute(
        """
        SELECT profile_id, writer_model, writer_reasoning_effort,
               topic_window, title_window, updated_at
        FROM profile_text_settings
        WHERE profile_id = ?
        """,
        (profile_id,),
    ).fetchone()
    if row is None:
        return TextSettings(
            profile_id=profile_id,
            writer_model=None,
            writer_reasoning_effort=None,
            topic_window=_DEFAULT_WINDOW,
            title_window=_DEFAULT_WINDOW,
            updated_at=None,
        )
    return TextSettings(
        profile_id=str(row["profile_id"]),
        writer_model=_optional_str(row["writer_model"]),
        writer_reasoning_effort=_optional_str(row["writer_reasoning_effort"]),
        topic_window=int(row["topic_window"]),
        title_window=int(row["title_window"]),
        updated_at=_optional_str(row["updated_at"]),
    )


def upsert_text_settings(
    connection: Connection,
    profile_id: str,
    writer_model: str | None = None,
    writer_reasoning_effort: str | None = None,
    topic_window: int = _DEFAULT_WINDOW,
    title_window: int = _DEFAULT_WINDOW,
    now: str | None = None,
) -> TextSettings:
    """Store writer settings and windows of one profile."""
    moment = now or _now()
    connection.begin()
    try:
        connection.execute(
            """
            INSERT INTO profile_text_settings (
                profile_id, writer_model, writer_reasoning_effort,
                topic_window, title_window, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET
                writer_model = excluded.writer_model,
                writer_reasoning_effort = excluded.writer_reasoning_effort,
                topic_window = excluded.topic_window,
                title_window = excluded.title_window,
                updated_at = excluded.updated_at
            """,
            (
                profile_id,
                writer_model,
                writer_reasoning_effort,
                topic_window,
                title_window,
                moment,
            ),
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return get_text_settings(connection, profile_id)


def pick_topic(
    connection: Connection,
    profile_id: str,
    now: str | None = None,
) -> TopicRecord | None:
    """Atomically pick and mark one active topic, or return ``None``.

    Unused topics go first, then topics outside the last ``topic_window``
    used ones (least recently used first). When every active topic is inside
    the window, the least recently used topic is repeated.
    """
    moment = now or _now()
    suffix = " FOR UPDATE" if connection.dialect == "postgres" else ""
    connection.begin()
    try:
        rows = connection.execute(
            f"SELECT {_TOPIC_COLUMNS} FROM profile_topics "
            f"WHERE profile_id = ? AND active = 1 ORDER BY id ASC{suffix}",
            (profile_id,),
        ).fetchall()
        topics = [_topic_from_row(row) for row in rows]
        if not topics:
            connection.commit()
            return None
        settings = get_text_settings(connection, profile_id)
        window = max(0, settings.topic_window)
        unused = [topic for topic in topics if topic.last_used_at is None]
        used = sorted(
            (topic for topic in topics if topic.last_used_at is not None),
            key=lambda topic: (topic.last_used_at or "", topic.id),
        )
        recent = sorted(
            used,
            key=lambda topic: (topic.last_used_at or "", topic.id),
            reverse=True,
        )[:window]
        recent_ids = {topic.id for topic in recent}
        outside = [topic for topic in used if topic.id not in recent_ids]
        if unused:
            chosen = unused[0]
        elif outside:
            chosen = outside[0]
        else:
            chosen = used[0]
        connection.execute(
            """
            UPDATE profile_topics
            SET last_used_at = ?, use_count = use_count + 1, updated_at = ?
            WHERE id = ?
            """,
            (moment, moment, chosen.id),
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return replace(
        chosen,
        last_used_at=moment,
        use_count=chosen.use_count + 1,
        updated_at=moment,
    )


def recent_titles(connection: Connection, profile_id: str) -> list[str]:
    """Return the latest ``title_window`` titles of one profile, newest first."""
    settings = get_text_settings(connection, profile_id)
    limit = settings.title_window
    if limit <= 0:
        return []
    rows = connection.execute(
        """
        SELECT title FROM profile_titles
        WHERE profile_id = ?
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """,
        (profile_id, limit),
    ).fetchall()
    return [str(row["title"]) for row in rows]


def record_title(
    connection: Connection,
    profile_id: str,
    title: str,
    source: str,
    run_id: str | None = None,
    file: str | None = None,
    now: str | None = None,
) -> bool:
    """Store one title unless its normalized key already exists."""
    key = title_key(title)
    clean = " ".join(title.split())
    moment = now or _now()
    connection.begin()
    try:
        cursor = connection.execute(
            """
            INSERT INTO profile_titles (
                profile_id, title, title_key, source, run_id, file, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id, title_key) DO NOTHING
            """,
            (profile_id, clean, key, source, run_id, file, moment),
        )
        inserted = cursor.rowcount > 0
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return inserted


def title_key(title: str) -> str:
    """Build the normalized uniqueness key of a profile title.

    The key ignores case, ``ё``/``е``, punctuation and extra whitespace, so
    titles that differ only in formatting collapse to one key.

    Raises:
        ValueError: The title has no letters or digits left.
    """
    folded = " ".join(title.split()).casefold().replace("ё", "е")
    key = _SPACES.sub(" ", _PUNCTUATION_SPACE.sub(" ", folded)).strip()
    if not key:
        raise ValueError("заголовок не содержит букв и цифр")
    return key


def _normalize_check(check: ProfileCheck | Mapping[str, Any]) -> ProfileCheck:
    """Return a validated check value from an object or a raw mapping."""
    if isinstance(check, ProfileCheck):
        return check
    check_id = str(check.get("id", check.get("check_id", ""))).strip()
    kind = str(check.get("kind", "")).strip()
    stage = str(check.get("stage", "")).strip()
    if not check_id or not kind or not stage:
        raise ValueError("проверка должна содержать id, kind и stage")
    return ProfileCheck(
        id=check_id,
        kind=kind,
        enabled=bool(check.get("enabled", True)),
        stage=stage,
        params=dict(_mapping(check.get("params"))),
        artifact=_optional_str(check.get("artifact")),
        thresholds=_float_mapping(check.get("thresholds")),
        prompt=_optional_str(check.get("prompt")),
        criteria=tuple(str(item) for item in _sequence(check.get("criteria"))),
        floors=_int_mapping(check.get("floors")),
        pass_score=_optional_int(check.get("pass_score")),
        model=_optional_str(check.get("model")),
        reasoning_effort=_optional_str(check.get("reasoning_effort")),
        frames=_optional_int(check.get("frames")),
        attempts=_optional_int(check.get("attempts")),
        timeout_seconds=_optional_float(check.get("timeout_seconds")),
        name=_optional_str(check.get("name")),
        description=_optional_str(check.get("description")),
    )


def _find_check(connection: Connection, profile_id: str, check_id: str) -> CheckRecord | None:
    """Return one stored check by its primary key."""
    row = connection.execute(
        f"SELECT {_CHECK_COLUMNS} FROM profile_checks WHERE profile_id = ? AND check_id = ?",
        (profile_id, check_id),
    ).fetchone()
    return None if row is None else _check_from_row(row)


def _prompt_from_row(row: Row) -> PromptRecord:
    """Build one prompt record from a database row."""
    return PromptRecord(
        id=int(row["id"]),
        profile_id=str(row["profile_id"]),
        role=str(row["role"]),
        card_id=str(row["card_id"]),
        title=str(row["title"]),
        description=str(row["description"]),
        body=str(row["body"]),
        position=int(row["position"]),
        enabled=bool(row["enabled"]),
        created_at=_optional_str(row["created_at"]) or "",
        updated_at=_optional_str(row["updated_at"]) or "",
    )


def _check_from_row(row: Row) -> CheckRecord:
    """Build one check record from a database row with parsed JSON fields."""
    criteria_raw = _load_json(row["criteria"])
    criteria = tuple(str(item) for item in criteria_raw) if isinstance(criteria_raw, list) else ()
    floors_raw = _load_json(row["floors"])
    floors = (
        {str(key): int(value) for key, value in floors_raw.items()}
        if isinstance(floors_raw, dict)
        else {}
    )
    thresholds_raw = _load_json(row["thresholds"])
    thresholds = (
        {str(key): float(value) for key, value in thresholds_raw.items()}
        if isinstance(thresholds_raw, dict)
        else {}
    )
    params_raw = _load_json(row["params"])
    params = (
        {str(key): value for key, value in params_raw.items()}
        if isinstance(params_raw, dict)
        else {}
    )
    timeout = row["timeout_seconds"]
    return CheckRecord(
        profile_id=str(row["profile_id"]),
        check_id=str(row["check_id"]),
        kind=str(row["kind"]),
        stage=str(row["stage"]),
        enabled=bool(row["enabled"]),
        position=int(row["position"]),
        name=_optional_str(row["name"]),
        description=_optional_str(row["description"]),
        model=_optional_str(row["model"]),
        reasoning_effort=_optional_str(row["reasoning_effort"]),
        prompt=_optional_str(row["prompt"]),
        criteria=criteria,
        floors=floors,
        pass_score=_optional_int(row["pass_score"]),
        thresholds=thresholds,
        params=params,
        artifact=_optional_str(row["artifact"]),
        frames=_optional_int(row["frames"]),
        attempts=_optional_int(row["attempts"]),
        timeout_seconds=None if timeout is None else float(timeout),
        created_at=_optional_str(row["created_at"]) or "",
        updated_at=_optional_str(row["updated_at"]) or "",
    )


def _topic_from_row(row: Row) -> TopicRecord:
    """Build one topic record from a database row."""
    return TopicRecord(
        id=int(row["id"]),
        profile_id=str(row["profile_id"]),
        text=str(row["text"]),
        active=bool(row["active"]),
        last_used_at=_optional_str(row["last_used_at"]),
        use_count=int(row["use_count"]),
        created_at=_optional_str(row["created_at"]) or "",
        updated_at=_optional_str(row["updated_at"]) or "",
    )


def _dump(value: object) -> str:
    """Encode one JSON column value."""
    return json.dumps(value, ensure_ascii=False)


def _load_json(raw: object) -> object:
    """Decode one optional JSON column; broken text yields ``None``."""
    if raw is None:
        return None
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return None


def _optional_str(value: object) -> str | None:
    """Return a stored string or ``None``."""
    return None if value is None else str(value)


def _optional_int(value: object) -> int | None:
    """Return a stored integer or ``None``."""
    if value is None:
        return None
    return int(str(value))


def _optional_float(value: object) -> float | None:
    """Return a stored float or ``None``."""
    if value is None:
        return None
    return float(str(value))


def _mapping(value: object) -> dict[str, object]:
    """Return a mapping input as a plain dictionary."""
    return dict(value) if isinstance(value, Mapping) else {}


def _sequence(value: object) -> tuple[object, ...]:
    """Return a sequence input as a tuple of items."""
    if isinstance(value, (list, tuple)):
        return tuple(value)
    return ()


def _int_mapping(value: object) -> dict[str, int]:
    """Coerce a JSON mapping of floors into integer values."""
    mapping = _mapping(value)
    return {str(key): int(str(item)) for key, item in mapping.items()}


def _float_mapping(value: object) -> dict[str, float]:
    """Coerce a JSON mapping of thresholds into float values."""
    mapping = _mapping(value)
    return {str(key): float(str(item)) for key, item in mapping.items()}


def _now() -> str:
    """Return the current UTC moment as an ISO 8601 string."""
    return datetime.now(UTC).isoformat()


__all__ = [
    "CheckRecord",
    "PromptRecord",
    "PromptVersionRecord",
    "TextSettings",
    "TopicRecord",
    "add_topic",
    "get_prompt",
    "get_text_settings",
    "list_checks",
    "list_prompt_versions",
    "list_prompts",
    "list_topics",
    "pick_topic",
    "recent_titles",
    "record_title",
    "title_key",
    "upsert_check",
    "upsert_prompt",
    "upsert_text_settings",
    "upsert_topics",
]
