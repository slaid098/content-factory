"""Text provenance of accepted generator cards.

The text step writes one row per accepted card after the canonical
``text/<stem>.json`` and its sidecar. The row repeats the item identity, so a
repeated tick cannot replace the first accepted card; a missing row is a
missing fact, not an error of the text step. Statements go through the shared
connection port so SQLite and PostgreSQL behave the same.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from content_factory.schemas.generator.text import TextProvenance
from content_factory.schemas.generator.text_report import TextReportRow

if TYPE_CHECKING:
    from content_factory.schemas.database.port import Connection, Row

_COLUMNS = (
    "run_id, profile, file, stock_stem, text_json, writer_model, judge_model, "
    "prompt_sha256, rubric_sha256, verdict_score, verdict_scores, "
    "verdict_reasons, verdict_failed, attempts, created_at, title, topic_id, "
    "topic_text, prompt_card_id, prompt_version, check_results"
)

_REPORT_SELECT = """
SELECT
    texts.stock_stem,
    COALESCE(titles.title, texts.title) AS title,
    texts.verdict_score,
    texts.verdict_scores,
    texts.verdict_failed,
    texts.writer_model,
    texts.judge_model,
    texts.prompt_sha256,
    texts.rubric_sha256,
    texts.created_at,
    texts.text_json
FROM generator_texts AS texts
INNER JOIN generator_items AS items
    ON items.run_id = texts.run_id
    AND items.profile = texts.profile
    AND items.file = texts.file
LEFT JOIN titles ON titles.sha256 = texts.stock_stem
WHERE texts.profile = ? AND items.status = 'done'
ORDER BY texts.created_at DESC, texts.stock_stem DESC
LIMIT ?
"""


_INSERT = """
INSERT INTO generator_texts (
    run_id, profile, file, stock_stem, text_json, writer_model, judge_model,
    prompt_sha256, rubric_sha256, verdict_score, verdict_scores,
    verdict_reasons, verdict_failed, attempts, created_at, title, topic_id,
    topic_text, prompt_card_id, prompt_version, check_results
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (run_id, profile, file) DO NOTHING
"""

_SELECT = """
SELECT {columns} FROM generator_texts
WHERE run_id = ? AND profile = ? AND file = ?
"""


def save_text(connection: Connection, provenance: TextProvenance) -> None:
    """Insert one provenance row unless the item already has one.

    The insert is a no-op on the existing primary key, so a repeated tick
    keeps the first accepted card and its verdict.

    Args:
        connection: Open connection to the operational database.
        provenance: Accepted card and the circumstances of its generation.
    """
    connection.execute(_INSERT, _params(provenance))
    connection.commit()


def load_text(
    connection: Connection,
    run_id: str,
    profile: str,
    file: str,
) -> TextProvenance | None:
    """Read the provenance of one accepted card, or ``None`` when absent.

    Args:
        connection: Open connection to the operational database.
        run_id: Run of the item.
        profile: Profile of the item.
        file: File name of the item inside its run.

    Returns:
        Stored provenance with parsed verdict fields, or ``None``.
    """
    row = connection.execute(
        _SELECT.format(columns=_COLUMNS),
        (run_id, profile, file),
    ).fetchone()
    return None if row is None else _row(row)


def list_report_rows(
    connection: Connection,
    profile: str,
    limit: int,
) -> list[TextReportRow]:
    """Read the newest accepted cards of one profile that became stock.

    Only items with ``status = 'done'`` are reported: a text card of an item
    that never reached the stock is not a published result. The profile is
    bound as a statement parameter, and the joins stay one-to-one because
    ``generator_texts`` and ``generator_items`` share the item primary key and
    ``titles`` is unique by ``sha256``.

    Args:
        connection: Open read-only connection to the operational database.
        profile: Profile identifier such as ``psychology/profile_9``.
        limit: Maximum number of rows; a non-positive value reads nothing.

    Returns:
        Report rows ordered by ``created_at DESC, stock_stem DESC``.
    """
    if limit <= 0:
        return []
    rows = connection.execute(_REPORT_SELECT, (profile, limit)).fetchall()
    return [
        TextReportRow(
            stock_stem=str(row["stock_stem"]),
            title=_optional_str(row["title"]),
            score=_optional_int(row["verdict_score"]),
            scores=_int_map(row["verdict_scores"]),
            failed=_str_tuple(row["verdict_failed"]),
            writer_model=str(row["writer_model"]),
            judge_model=_optional_str(row["judge_model"]),
            prompt_sha256=str(row["prompt_sha256"]),
            rubric_sha256=_optional_str(row["rubric_sha256"]),
            created_at=str(row["created_at"]),
            text_json=str(row["text_json"]),
        )
        for row in rows
    ]


def _params(provenance: TextProvenance) -> tuple[object, ...]:
    """Return the insert parameters of one provenance row."""
    judge_enabled = provenance.judge_model is not None
    return (
        provenance.run_id,
        provenance.profile,
        provenance.file,
        provenance.stock_stem,
        provenance.text_json,
        provenance.writer_model,
        provenance.judge_model,
        provenance.prompt_sha256,
        provenance.rubric_sha256,
        provenance.verdict_score,
        _dump(provenance.verdict_scores) if judge_enabled else None,
        _dump(provenance.verdict_reasons) if judge_enabled else None,
        _dump(list(provenance.verdict_failed)) if judge_enabled else None,
        provenance.attempts,
        provenance.created_at,
        provenance.title,
        provenance.topic_id,
        provenance.topic_text,
        provenance.prompt_card_id,
        provenance.prompt_version,
        _dump([dict(item) for item in provenance.check_results])
        if provenance.check_results
        else None,
    )


def _row(row: Row) -> TextProvenance:
    """Build one provenance value from a database row."""
    return TextProvenance(
        run_id=str(row["run_id"]),
        profile=str(row["profile"]),
        file=str(row["file"]),
        stock_stem=str(row["stock_stem"]),
        text_json=str(row["text_json"]),
        writer_model=str(row["writer_model"]),
        judge_model=_optional_str(row["judge_model"]),
        prompt_sha256=str(row["prompt_sha256"]),
        rubric_sha256=_optional_str(row["rubric_sha256"]),
        verdict_score=_optional_int(row["verdict_score"]),
        verdict_scores=_int_map(row["verdict_scores"]),
        verdict_reasons=_str_map(row["verdict_reasons"]),
        verdict_failed=_str_tuple(row["verdict_failed"]),
        attempts=int(row["attempts"]),
        created_at=str(row["created_at"]),
        title=_optional_str(row["title"]),
        topic_id=_optional_int(row["topic_id"]),
        topic_text=_optional_str(row["topic_text"]),
        prompt_card_id=_optional_str(row["prompt_card_id"]),
        prompt_version=_optional_int(row["prompt_version"]),
        check_results=_check_results(row["check_results"]),
    )


def _dump(value: object) -> str:
    """Encode one verdict field as JSON."""
    return json.dumps(value, ensure_ascii=False)


def _optional_str(value: object) -> str | None:
    """Return a stored string or ``None``."""
    return None if value is None else str(value)


def _optional_int(value: object) -> int | None:
    """Return a stored integer or ``None``."""
    return None if value is None else int(str(value))


def _int_map(raw: object) -> dict[str, int]:
    """Parse a stored JSON object of integer scores.

    A missing or broken document yields an empty mapping so one bad legacy
    row cannot stop a report.
    """
    payload = _json(raw)
    if not isinstance(payload, dict):
        return {}
    scores: dict[str, int] = {}
    for name, value in payload.items():
        try:
            scores[str(name)] = int(value)
        except (TypeError, ValueError):
            return {}
    return scores


def _str_map(raw: object) -> dict[str, str]:
    """Parse a stored JSON object of reasons; ``NULL`` means empty."""
    payload = _json(raw)
    if not isinstance(payload, dict):
        return {}
    return {str(name): str(value) for name, value in payload.items()}


def _str_tuple(raw: object) -> tuple[str, ...]:
    """Parse a stored JSON array of failed criteria; ``NULL`` means empty."""
    payload = _json(raw)
    if not isinstance(payload, list):
        return ()
    return tuple(str(value) for value in payload)


def _check_results(raw: object) -> tuple[dict[str, object], ...]:
    """Parse stored JSON check verdicts; broken or empty values yield ``()``."""
    payload = _json(raw)
    if not isinstance(payload, list):
        return ()
    return tuple(dict(item) for item in payload if isinstance(item, dict))


def _json(raw: object) -> object:
    """Decode one optional JSON column; a broken document means empty."""
    if raw is None:
        return None
    try:
        return json.loads(str(raw))
    except (TypeError, ValueError):
        return None


__all__ = ["list_report_rows", "load_text", "save_text"]
